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
      if (sameSite && ACTIONS[action] === "events") return { kind: "events", offset: 0 };
      if (sameSite || CALENDAR_API_HOSTS.indexOf(host) >= 0) {
        // Any other answer of the calendar page: searched for events, which are added (an
        // answer like this is not known to hold a whole month).
        return { kind: "events", offset: 1 };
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
  // other zones are left without one and read in the computer's time zone).
  function when(v) {
    let text = str(v);
    let zone = "";
    if (!text && v && typeof v === "object") {
      text = str(pick(v, "DateTime"));
      zone = str(pick(v, "TimeZone")) || "";
    }
    if (!text) return null;
    text = text.replace(/(\.\d{3})\d+/, "$1"); // at most milliseconds
    if (zone.toUpperCase() === "UTC" && !/(Z|[+-]\d\d:?\d\d)$/.test(text)) text += "Z";
    return text;
  }

  // A calendar event (an appointment or meeting, or one occurrence of a series).
  function asEvent(o) {
    const rawId = pick(o, "ItemId", "Id");
    const itemId = typeof rawId === "string" ? rawId : id(rawId);
    if (!itemId) return null;
    const cls = str(pick(o, "ItemClass")) || "";
    const type = (str(o.__type) || "") + " " + (str(o["@odata.type"]) || "") + " " + (str(o.__typename) || "");
    const allDay = pick(o, "IsAllDayEvent", "IsAllDay");
    const isEvent =
      /CalendarItem|event/i.test(type) || cls.indexOf("IPM.Appointment") === 0 || typeof allDay === "boolean";
    const start = when(pick(o, "Start"));
    const end = when(pick(o, "End"));
    if (!isEvent || !start || !end) return null;
    const loc = pick(o, "Location");
    const location =
      str(loc) || (loc && typeof loc === "object" ? str(pick(loc, "DisplayName")) || "" : "");
    const orgRaw = pick(o, "Organizer");
    let organizer = "";
    if (orgRaw && typeof orgRaw === "object") {
      const ea = pick(orgRaw, "EmailAddress");
      if (ea && typeof ea === "object") organizer = str(pick(ea, "Address")) || str(pick(ea, "Name")) || "";
      else {
        const p = person(orgRaw);
        organizer = p ? p.email || p.name : "";
      }
    }
    return {
      remote_id: itemId,
      uid: str(pick(o, "UID", "ICalUid", "ICalUId")) || "",
      subject: str(pick(o, "Subject")) || "",
      start,
      end,
      all_day: allDay === true,
      location: location || "",
      organizer,
      cancelled: pick(o, "IsCancelled") === true,
      preview: str(pick(o, "Preview", "BodyPreview")) || "",
      series: str(pick(o, "CalendarItemType", "Type")) || "",
    };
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
    const event = asEvent(value);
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

  function handle(info, data, contentType) {
    try {
      // Answers searched only in case they hold events: JSON ones only.
      if (info.offset === 1 && info.kind === "events" && !/json/i.test(contentType || "")) return;
      if (typeof data === "string") {
        if (data.length > MAX_TEXT) return;
        data = JSON.parse(data);
      }
      const found = [];
      walk(data, info.kind, found, 0);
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
                  resp.clone().text().then((t) => handle(info, t, type), () => {});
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
              if (type === "" || type === "text") handle(info, xhr.responseText, ct);
              else if (type === "json") handle(info, xhr.response, "application/json");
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
