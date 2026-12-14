"""In-process fakes of the REST services MailHub talks to (Google, Microsoft Graph). Each fake
is an object with ``handle(request) -> httpx.Response``; ``HostRouter`` sends each request to
the fake for its host, so one ``httpx`` transport can serve the whole app in a test."""
