// Injected by mailhub's desktop window into its hidden collector page only (one per web account
// whose mail is collected), in the page's main world at document creation. Never into the page
// the user sees.
//
// It watches the answers Outlook on the web's own page gets to its own mail and calendar
// requests (/owa/service.svc FindConversation, FindItem, GetConversationItems, GetItem,
// GetCalendarView, and /owa/startupdata.ashx), reduces them here to message and event fields,
// and hands only those fields to mailhub's isolated-world script as a "mailhub:collected" event
// (a JSON string). It makes no
// request of its own, reads no request header except the name of the operation ("Action"),
// never touches credentials or storage, and leaves every answer to the page untouched.
//
// The hidden page also must not show the site's desktop notifications a second time.
(() => {
  "use strict";
  if (window.__mailhubCollectorHook) return;
  try {
    Object.defineProperty(window, "__mailhubCollectorHook", { value: true });
  } catch (e) {
    return;
  }

  const ACTIONS = {
    FindConversation: "list",
    FindItem: "list",
    GetConversationItems: "items",
    GetItem: "items",
    GetCalendarView: "events",
    FindCalendarItems: "events",
  };
  const MAX_TEXT = 30000000;
  const MAX_RECORDS = 3000;
  const MAX_DEPTH = 40;
  const SKIP_CLASSES = ["IPM.Appointment", "IPM.Task", "IPM.Contact", "IPM.StickyNote"];
  // The site's hosts: Outlook on the web moves between outlook.office.com and
  // outlook.cloud.microsoft (and calls one from the other).
  const SITE_HOSTS = __MAILHUB_SITE_HOSTS__;

  // For the collection status shown to the user when nothing is found: only the names of the
  // Outlook operations the page called (never their content).
  function note(label) {
    try {
      document.dispatchEvent(new CustomEvent("mailhub:seen", { detail: String(label).slice(0, 60) }));
    } catch (e) {
      // ignore
    }
  }

  // -- which requests ----------------------------------------------------------------------------

  function actionFromBody(body) {
    const m = /"__type"\s*:\s*"(\w+?)(?:Json)?Request\b/.exec(body || "");
    return m ? m[1] : null;
  }

  function findOffset(value, depth) {
    if (!value || typeof value !== "object" || depth > 6) return null;
    if (value.Paging && typeof value.Paging === "object") {
      const o = Number(value.Paging.Offset);
      if (Number.isInteger(o) && o >= 0) return o;
    }
    for (const key of Object.keys(value)) {
      const o = findOffset(value[key], depth + 1);
      if (o !== null) return o;
    }
    return null;
  }

  function offsetOf(body) {
    if (typeof body !== "string" || !body) return 0;
    try {
      const o = findOffset(JSON.parse(body), 0);
      return o === null ? 0 : o;
    } catch (e) {
      return 0;
    }
  }

  function operationName(body) {
    const m = /"operationName"\s*:\s*"([\w.-]{1,60})"/.exec(body || "");
    return m ? m[1] : "";
  }

  // Microsoft hosts the Outlook calendar page may also load its events from.
  const CALENDAR_API_HOSTS = ["substrate.office.com", "outlook.office365.com", "graph.microsoft.com"];
  const onCalendarPage = () => window.location.pathname.toLowerCase().indexOf("/calendar") >= 0;

  // -> {kind, offset} for a request worth watching, else null
  function describe(url, actionHeader, body) {
    let u;
    try {
      u = new URL(String(url), window.location.href);
    } catch (e) {
      return null;
    }
    const host = u.hostname.toLowerCase();
    const sameSite = u.origin === window.location.origin || SITE_HOSTS.indexOf(host) >= 0;
    if (onCalendarPage()) {
      // Which calendar requests the page makes (host and the start of the path, never the
      // query), for the status when no event is found.
      const parts = u.pathname.split("/").filter(Boolean).slice(0, 3).join("/");
      note((sameSite ? "" : host) + "/" + parts);
      const action = u.searchParams.get("action") || actionHeader || actionFromBody(body) || "";
      // The name of the operation too (a service.svc action, a GraphQL operationName).
      const op = action || u.searchParams.get("operationName") || operationName(body);
      if (op) note(parts.split("/").pop() + ":" + op);
      const label = (sameSite ? "" : host) + "/" + parts + (op ? ":" + op : "");
      if (sameSite && ACTIONS[action] === "events") return { kind: "events", offset: 0, label };
      if (sameSite || CALENDAR_API_HOSTS.indexOf(host) >= 0) {
        // Any other answer of the calendar page: searched for events, which are added (an
        // answer like this is not known to hold a whole month).
        return { kind: "events", offset: 1, label };
      }
      return null;
    }
    if (!sameSite) {
      return null;
    }
    const path = u.pathname.toLowerCase();
    if (path.indexOf("/owa/startupdata.ashx") >= 0) {
      note("startupdata");
      return { kind: "list", offset: 0 };
    }
    if (path.indexOf("/owa/service.svc") < 0) {
      if (path.indexOf("/owa/") >= 0) note(path.split("/").slice(0, 4).join("/"));
      return null;
    }
    const action =
      u.searchParams.get("action") || actionHeader || actionFromBody(body) || "";
    note(action || "service.svc");
    const kind = ACTIONS[action];
    if (!kind) return null;
    return { kind, offset: kind === "list" ? offsetOf(body) : 0 };
  }

  // -- reducing an answer to message fields -----------------------------------------------------

  const str = (v) => (typeof v === "string" ? v : null);
  const id = (v) => (v && typeof v === "object" ? str(v.Id) : null);

  function person(p) {
    const m = p && typeof p === "object" ? p.Mailbox || p : null;
    if (!m || typeof m !== "object") return null;
    const name = str(m.Name) || "";
    const email = str(m.EmailAddress) || "";
    return name || email ? { name, email } : null;
  }

  function people(list) {
    if (!Array.isArray(list)) return [];
    return list.slice(0, 100).map(person).filter(Boolean);
  }

  function body(b) {
    if (!b || typeof b !== "object" || typeof b.Value !== "string") return null;
    const html = String(b.BodyType || "").toUpperCase() === "HTML";
    return { type: html ? "html" : "text", content: b.Value };
  }

  // An item's attachments as its answer lists them (no bytes: the id is Outlook's own, kept to
  // open it there). Outlook's service.svc says {"__type": "FileAttachment:#Exchange", Name, Size,
  // ContentType, IsInline, ContentId, AttachmentId: {Id}} (also ItemAttachment and
  // ReferenceAttachment); GraphQL answers say name, size, contentType, isInline, id, sometimes
  // as a connection ({nodes} or {edges: [{node}]}). undefined when the answer lists none.
  const MAX_ATTACHMENTS = 50;
  const MAX_ATTACHMENT_NAME = 500;

  function attachmentList(v) {
    if (Array.isArray(v)) return v;
    if (!v || typeof v !== "object") return null;
    for (const k of ["nodes", "edges", "value", "items"]) {
      if (Array.isArray(v[k])) return v[k].map((e) => (e && typeof e === "object" && e.node) || e);
    }
    return null;
  }

  function attachment(a) {
    if (!a || typeof a !== "object") return null;
    const type = (str(a.__type) || "") + " " + (str(a["@odata.type"]) || "") + " " + (str(a.__typename) || "");
    const name = str(pick(a, "Name", "FileName", "DisplayName")) || "";
    const rawId = pick(a, "AttachmentId", "Id");
    const ref = typeof rawId === "string" ? rawId : id(rawId) || str(rawId && rawId.id);
    if (!name && !ref) return null;
    let ctype = str(pick(a, "ContentType", "MimeType"));
    if (!ctype) ctype = /ItemAttachment/i.test(type) ? "message/rfc822" : "application/octet-stream";
    const size = Number(pick(a, "Size"));
    const cid = str(pick(a, "ContentId"));
    return {
      name: name.slice(0, MAX_ATTACHMENT_NAME),
      size: Number.isFinite(size) && size >= 0 ? Math.floor(size) : 0,
      content_type: ctype.slice(0, 200),
      inline: pick(a, "IsInline", "Inline") === true,
      content_id: cid ? cid.slice(0, 500) : null,
      ref: ref && ref.length <= 1000 ? ref : null,
    };
  }

  function attachments(o) {
    const list = attachmentList(pick(o, "Attachments"));
    if (!list) return undefined;
    const out = [];
    for (const a of list) {
      if (out.length >= MAX_ATTACHMENTS) break;
      const x = attachment(a);
      if (x) out.push(x);
    }
    return out;
  }

  function asItem(o) {
    const itemId = id(o.ItemId);
    if (!itemId) return null;
    if (!("Subject" in o || "DateTimeReceived" in o || "DateTimeSent" in o)) return null;
    const cls = str(o.ItemClass) || "";
    if (SKIP_CLASSES.some((c) => cls.indexOf(c) === 0)) return null;
    if (/CalendarItem|Task|Contact|Persona/.test(str(o.__type) || "")) return null;
    return {
      remote_id: itemId,
      conversation_id: id(o.ConversationId),
      open_id: itemId,
      internet_message_id: str(o.InternetMessageId),
      subject: str(o.Subject) || "",
      from: person(o.From) || person(o.Sender),
      to: people(o.ToRecipients),
      cc: people(o.CcRecipients),
      date: str(o.DateTimeReceived) || str(o.DateTimeSent),
      preview: str(o.Preview) || "",
      is_read: typeof o.IsRead === "boolean" ? o.IsRead : true,
      is_flagged: !!(o.Flag && o.Flag.FlagStatus === "Flagged"),
      has_attachments: o.HasAttachments === true,
      body: body(o.UniqueBody) || body(o.NewBodyContent) || body(o.Body),
      attachments: attachments(o),
      item_class: cls || null, // inbox tabs: meeting requests are IPM.Schedule.Meeting.*
    };
  }

  function asConversation(o) {
    const convId = id(o.ConversationId);
    if (!convId || typeof o.ConversationTopic !== "string") return null;
    const itemIds = (Array.isArray(o.ItemIds) ? o.ItemIds : []).map(id).filter(Boolean);
    const senders = Array.isArray(o.UniqueSenders) ? o.UniqueSenders : [];
    const firstSender = str(senders[0]);
    return {
      remote_id: "conv:" + convId,
      conversation_id: convId,
      open_id: itemIds.length ? itemIds[itemIds.length - 1] : null,
      folder_item_ids: itemIds,
      subject: o.ConversationTopic,
      from: person(o.LastSender) || (firstSender ? { name: firstSender, email: "" } : null),
      date: str(o.LastDeliveryTime) || str(o.LastDeliveryOrRenewTime),
      preview: str(o.Preview) || "",
      is_read: Number(o.UnreadCount) === 0,
      is_flagged: o.FlagStatus === "Flagged",
      has_attachments: o.HasAttachments === true,
      // Inbox tabs: a conversation knows its messages' item classes and recipients' names.
      item_class: (Array.isArray(o.ItemClasses) ? o.ItemClasses : []).map(str).filter(Boolean).join(" ") || null,
      to: (Array.isArray(o.UniqueRecipients) ? o.UniqueRecipients : [])
        .map(str)
        .filter(Boolean)
        .slice(0, 100)
        .map((n) => ({ name: n, email: "" })),
    };
  }

  // A field in any letter case (Outlook's service.svc says "Start", its REST and GraphQL
  // answers say "start").
  function pick(o, ...names) {
    for (const n of names) {
      if (n in o) return o[n];
      const lower = n.charAt(0).toLowerCase() + n.slice(1);
      if (lower in o) return o[lower];
    }
    return undefined;
  }

  // A time as text: "2026-03-04T10:00:00-05:00", or {DateTime, TimeZone} ("UTC" gets a Z;
  // other zones are left without one and read in the computer's time zone). Anything that is not
  // an ISO date and time is no time.
  const ISO_TIME = /^\d{4}-\d\d-\d\d(T\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:?\d\d)?)?$/;
  function when(v) {
    let text = str(v);
    let zone = "";
    if (!text && v && typeof v === "object") {
      text = str(pick(v, "DateTime", "Date", "Value", "UtcDateTime"));
      zone = str(pick(v, "TimeZone", "TimeZoneId")) || "";
    }
    if (!text) return null;
    text = text.trim().replace(/(\.\d{3})\d+/, "$1"); // at most milliseconds
    if (!ISO_TIME.test(text)) return null;
    if (/^(UTC|GMT|Etc\/UTC)$/i.test(zone) && !/(Z|[+-]\d\d:?\d\d)$/.test(text) && text.length > 10) {
      text += "Z";
    }
    return text;
  }

  const START_KEYS = ["Start", "StartTime", "StartDateTime", "StartDate", "StartTimeUtc", "StartUtc"];
  const END_KEYS = ["End", "EndTime", "EndDateTime", "EndDate", "EndTimeUtc", "EndUtc"];
  const ID_KEYS = ["ItemId", "Id", "EventId", "ImmutableId", "CalendarItemId", "InstanceKey"];
  const SUBJECT_KEYS = ["Subject", "Title"];

  // A calendar event (an appointment or meeting, or one occurrence of a series): Outlook's
  // service.svc, REST and GraphQL answers name its fields differently.
  function asEvent(o, kind) {
    const start = when(pick(o, ...START_KEYS));
    const end = when(pick(o, ...END_KEYS));
    if (!start || !end) return null;
    let itemId = null;
    for (const k of ID_KEYS) {
      const raw = pick(o, k);
      itemId = typeof raw === "string" && raw ? raw : id(raw);
      if (itemId) break;
    }
    if (!itemId) return null;
    const cls = str(pick(o, "ItemClass")) || "";
    if (cls && cls.indexOf("IPM.Appointment") !== 0) return null; // a message, task...
    const type = (str(o.__type) || "") + " " + (str(o["@odata.type"]) || "") + " " + (str(o.__typename) || "");
    if (/Reminder|Task|Message|Mail|Conversation|Person|Contact|Group/i.test(type)) return null;
    const allDay = pick(o, "IsAllDayEvent", "IsAllDay", "AllDay");
    const subject = pick(o, ...SUBJECT_KEYS);
    // In mail answers only what says it is a calendar item; in the calendar page's answers
    // also anything with a subject, a start and an end.
    const isEvent =
      /CalendarItem|Event|Appointment|Occurrence/i.test(type) ||
      cls.indexOf("IPM.Appointment") === 0 ||
      (kind === "events" && (typeof allDay === "boolean" || typeof subject === "string"));
    if (!isEvent) return null;
    const loc = pick(o, "Location", "Locations");
    const first = Array.isArray(loc) ? loc[0] : loc;
    const location =
      str(first) || (first && typeof first === "object" ? str(pick(first, "DisplayName", "Name")) || "" : "");
    const orgRaw = pick(o, "Organizer");
    let organizer = "";
    if (typeof orgRaw === "string") organizer = orgRaw;
    else if (orgRaw && typeof orgRaw === "object") {
      const ea = pick(orgRaw, "EmailAddress");
      if (ea && typeof ea === "object") organizer = str(pick(ea, "Address")) || str(pick(ea, "Name")) || "";
      else {
        const p = person(orgRaw);
        organizer = p ? p.email || p.name : str(pick(orgRaw, "Address", "Name")) || "";
      }
    }
    const series = pick(o, "CalendarItemType", "Type");
    return {
      remote_id: itemId,
      uid: str(pick(o, "UID", "ICalUid", "ICalUId", "Uid")) || "",
      subject: str(subject) || "",
      start,
      end,
      all_day: allDay === true,
      location: location || "",
      organizer,
      cancelled: pick(o, "IsCancelled") === true,
      preview: str(pick(o, "Preview", "BodyPreview")) || "",
      series: str(series) || "",
    };
  }

  // For the status when no event is found: how many objects in an answer of the calendar page
  // have a start and an end, and the names of the fields of the first one (never their values).
  function shapeOf(value, acc, depth) {
    if (!value || typeof value !== "object" || depth > MAX_DEPTH || acc.n >= 1000) return;
    if (Array.isArray(value)) {
      for (const v of value) shapeOf(v, acc, depth + 1);
      return;
    }
    const keys = Object.keys(value);
    const lower = keys.map((k) => k.toLowerCase());
    if (lower.some((k) => k.indexOf("start") >= 0) && lower.some((k) => k.indexOf("end") >= 0)) {
      acc.n += 1;
      if (!acc.keys) acc.keys = keys.slice(0, 14).map((k) => k.slice(0, 24)).join("|");
    }
    for (const k of keys) shapeOf(value[k], acc, depth + 1);
  }

  function shape(label) {
    try {
      document.dispatchEvent(new CustomEvent("mailhub:shape", { detail: String(label).slice(0, 400) }));
    } catch (e) {
      // ignore
    }
  }

  // Outlook wraps its answers in shapes that vary, so the whole answer is searched.
  function walk(value, kind, out, depth) {
    if (out.length >= MAX_RECORDS || depth > MAX_DEPTH || !value || typeof value !== "object") {
      return;
    }
    if (Array.isArray(value)) {
      for (const v of value) walk(v, kind, out, depth + 1);
      return;
    }
    const event = asEvent(value, kind);
    if (event) {
      out.push(Object.assign({ __event: true }, event));
      return;
    }
    if (kind === "list") {
      const conv = asConversation(value);
      if (conv) {
        out.push(conv);
        return;
      }
    }
    const item = asItem(value);
    if (item) {
      out.push(item);
      return;
    }
    for (const key of Object.keys(value)) walk(value[key], kind, out, depth + 1);
  }

  // An answer's text as JSON whatever its content type: one document, a protective prefix
  // (")]}'" or "for(;;);"), JSON lines, or the JSON parts of a multipart answer (GraphQL
  // @defer and streaming). null when it holds no JSON.
  function parseText(text) {
    if (typeof text !== "string" || text.length > MAX_TEXT) return null;
    let t = text.replace(/^\uFEFF/, "").replace(/^\s*(\)\]\}'[,]?|for\s*\(;;\);|while\s*\(1\);)/, "").trim();
    if (!t) return null;
    if (t[0] === "{" || t[0] === "[") {
      try {
        return JSON.parse(t);
      } catch (e) {
        // JSON lines or parts, below
      }
    }
    const parts = [];
    for (const line of t.split(/\r?\n/)) {
      const l = line.trim();
      if (l[0] !== "{" && l[0] !== "[") continue;
      try {
        parts.push(JSON.parse(l));
      } catch (e) {
        // not a whole document on one line
      }
    }
    return parts.length ? parts : null;
  }

  function handle(info, data, contentType, label) {
    try {
      if (typeof data === "string") {
        data = parseText(data);
        if (data === null) {
          if (info.offset === 1 && label) shape(label + " not JSON (" + String(contentType).slice(0, 40) + ")");
          return;
        }
      }
      const found = [];
      walk(data, info.kind, found, 0);
      if (info.kind === "events" && label) {
        const acc = { n: 0, keys: "" };
        shapeOf(data, acc, 0);
        const events = found.filter((r) => r.__event).length;
        if (acc.n || events) shape(label + " events=" + events + " timed=" + acc.n + (acc.keys ? " fields=" + acc.keys : ""));
      }
      // Messages and events go apart: events as an "events" capture of their own.
      const records = [];
      const events = [];
      for (const r of found) {
        if (r.__event) {
          delete r.__event;
          events.push(r);
        } else {
          records.push(r);
        }
      }
      const send = (kind, list, offset) => {
        const detail = JSON.stringify({ kind, offset, records: list });
        document.dispatchEvent(new CustomEvent("mailhub:collected", { detail }));
      };
      if (records.length && info.kind !== "events") send(info.kind, records, info.offset);
      // GetCalendarView's answer (offset 0) holds the whole range: sent even without events,
      // since an empty month is news too. Other answers (offset 1) only when they hold events.
      if (info.kind === "events" && info.offset === 1) {
        if (events.length) send("events", events, 1);
      } else if (events.length || info.kind === "events") {
        send("events", events, 0);
      }
    } catch (e) {
      // never disturb the page
    }
  }

  // -- watching the page's own requests ---------------------------------------------------------

  function headerAction(headers) {
    try {
      if (!headers) return null;
      if (typeof headers.get === "function") return headers.get("Action");
      if (Array.isArray(headers)) {
        const pair = headers.find((h) => h && String(h[0]).toLowerCase() === "action");
        return pair ? String(pair[1]) : null;
      }
      const v = headers.Action || headers.action;
      return typeof v === "string" ? v : null;
    } catch (e) {
      return null;
    }
  }

  const origFetch = window.fetch;
  if (typeof origFetch === "function") {
    window.fetch = function fetch(input, init) {
      const result = origFetch.apply(this, arguments);
      try {
        const isRequest = typeof Request !== "undefined" && input instanceof Request;
        const url = isRequest ? input.url : input;
        const action =
          headerAction(init && init.headers) || (isRequest ? headerAction(input.headers) : null);
        const info = describe(url, action, init && typeof init.body === "string" ? init.body : "");
        if (info) {
          result.then(
            (resp) => {
              try {
                if (resp && resp.ok) {
                  const type = resp.headers.get("content-type") || "";
                  resp.clone().text().then((t) => handle(info, t, type, info.label), () => {});
                }
              } catch (e) {
                // ignore
              }
            },
            () => {},
          );
        }
      } catch (e) {
        // ignore
      }
      return result;
    };
  }

  const XHR = window.XMLHttpRequest && window.XMLHttpRequest.prototype;
  if (XHR) {
    const state = new WeakMap();
    const origOpen = XHR.open;
    const origSetHeader = XHR.setRequestHeader;
    const origSend = XHR.send;
    XHR.open = function open(method, url) {
      try {
        state.set(this, { url: String(url), action: null });
      } catch (e) {
        // ignore
      }
      return origOpen.apply(this, arguments);
    };
    XHR.setRequestHeader = function setRequestHeader(name, value) {
      try {
        const s = state.get(this);
        if (s && String(name).toLowerCase() === "action") s.action = String(value);
      } catch (e) {
        // ignore
      }
      return origSetHeader.apply(this, arguments);
    };
    XHR.send = function send(reqBody) {
      try {
        const s = state.get(this);
        const info = s && describe(s.url, s.action, typeof reqBody === "string" ? reqBody : "");
        if (info) {
          const xhr = this;
          xhr.addEventListener("load", () => {
            try {
              if (xhr.status < 200 || xhr.status >= 300) return;
              const type = xhr.responseType;
              const ct = xhr.getResponseHeader("content-type") || "";
              if (type === "" || type === "text") handle(info, xhr.responseText, ct, info.label);
              else if (type === "json") handle(info, xhr.response, "application/json", info.label);
              else if (info.label) shape(info.label + " answer type " + String(type).slice(0, 20));
            } catch (e) {
              // ignore
            }
          });
        }
      } catch (e) {
        // ignore
      }
      return origSend.apply(this, arguments);
    };
  }

  // For the status: whether the page loads data in workers, which this script cannot watch
  // (the name of the worker's script only).
  for (const name of ["Worker", "SharedWorker"]) {
    try {
      const Orig = window[name];
      if (typeof Orig !== "function") continue;
      window[name] = new Proxy(Orig, {
        construct(target, args, newTarget) {
          try {
            const url = new URL(String(args[0]), window.location.href);
            const file = url.protocol === "blob:" ? "blob" : url.pathname.split("/").pop();
            note(name + ":" + String(file).slice(0, 40));
          } catch (e) {
            // ignore
          }
          return Reflect.construct(target, args, newTarget);
        },
      });
    } catch (e) {
      // ignore
    }
  }

  // No desktop notifications from the hidden page (the page the user sees shows them).
  try {
    const Denied = function Notification() {
      throw new TypeError("Notifications are off in this page");
    };
    Object.defineProperty(Denied, "permission", { get: () => "denied" });
    Denied.requestPermission = (cb) => {
      if (typeof cb === "function") cb("denied");
      return Promise.resolve("denied");
    };
    window.Notification = Denied;
  } catch (e) {
    // ignore
  }
})();
