"use strict";

/** Mass upgrade schedules are entered and shown in the server timezone. */
function labelScheduleTimezone(container) {
  const serverTimezone = container.data("server-tz") || "";
  const text = interpolate(gettext("Entered in the server timezone (%s)."), [
    serverTimezone,
  ]);
  container.find(".ow-schedule-tz-note").text(text);
}
