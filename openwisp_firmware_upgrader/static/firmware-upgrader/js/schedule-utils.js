"use strict";

const batchDateTimeFormatElement = document.getElementById("ow-batch-datetime-format");
const batchDateTimeFormat =
  batchDateTimeFormatElement && JSON.parse(batchDateTimeFormatElement.textContent);

/** Return the browser's IANA timezone, or "" to request server-time interpretation. */
function getBrowserTimezone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch (error) {
    return "";
  }
}

/** Keep the schedule's timezone explanation consistent with backend interpretation. */
function labelScheduleTimezone(container, browserTimezone) {
  const serverTimezone = container.data("server-tz") || "";
  let text;
  if (browserTimezone) {
    // These inputs are interpreted in the submitted browser timezone, not the
    // server timezone. Django's usual server-offset warning would be misleading.
    django.jQuery("body").removeAttr("data-admin-utc-offset");
    text = interpolate(gettext("Entered in your timezone (%s)."), [browserTimezone]);
    if (serverTimezone) {
      text += " " + interpolate(gettext("The server runs in %s."), [serverTimezone]);
    }
  } else {
    // An empty scheduled_at_tz makes the backend use its current timezone.
    text = interpolate(gettext("Entered in the server timezone (%s)."), [
      serverTimezone,
    ]);
  }
  container.find(".ow-schedule-tz-note").text(text);
}

function showDatesInBrowserTimezone() {
  const browserTimezone = getBrowserTimezone();
  if (!browserTimezone) {
    return;
  }
  document.querySelectorAll("time.ow-browser-datetime").forEach(function (element) {
    const date = new Date(element.getAttribute("datetime"));
    if (isNaN(date.getTime())) {
      return;
    }
    let text = formatBatchDateTime(date);
    if (element.hasAttribute("data-show-timezone")) {
      text += " (" + browserTimezone + ")";
    }
    element.textContent = text;
  });
}

/**
 * Format the browser-local time the same way on page load and live updates.
 * Django supplies the pattern because Intl chooses its own hour cycle,
 * punctuation, and month abbreviations, even for the same language.
 */
function formatBatchDateTime(value) {
  const date = new Date(value);
  const locale = window.djangoLocale || document.documentElement.lang;
  if (batchDateTimeFormat) {
    const { pattern, months, weekdays, am, pm, AM, PM, midnight, noon } =
      batchDateTimeFormat;
    const pad = (number) => String(number).padStart(2, "0");
    const hours = date.getHours();
    const minutes = date.getMinutes();
    const hour12 = hours % 12 || 12;
    const period = hours < 12 ? am : pm;
    const time12 = minutes ? `${hour12}:${pad(minutes)}` : String(hour12);
    const namedTime = minutes === 0 ? { 0: midnight, 12: noon }[hours] : undefined;
    const parts = {
      a: period,
      A: hours < 12 ? AM : PM,
      d: pad(date.getDate()),
      f: time12,
      g: hour12,
      G: hours,
      h: pad(hour12),
      H: pad(hours),
      i: pad(minutes),
      j: date.getDate(),
      m: pad(date.getMonth() + 1),
      n: date.getMonth() + 1,
      P: namedTime || `${time12} ${period}`,
      s: pad(date.getSeconds()),
      y: pad(date.getFullYear() % 100),
      Y: date.getFullYear(),
    };
    let supported = true;
    const text = pattern.replace(
      /\\(.)|[aAbcdDeEfFgGhHiIjlLmMnNoOPrsStTUuwWyYzZ]/g,
      (token, literal) => {
        if (literal !== undefined) return literal;
        if (token in parts) return parts[token];
        if (token in months) return months[token][date.getMonth()];
        if (token in weekdays) return weekdays[token][date.getDay()];
        if (token === "T") {
          return new Intl.DateTimeFormat("en", { timeZoneName: "short" })
            .formatToParts(date)
            .find((part) => part.type === "timeZoneName").value;
        }
        supported = false;
        return token;
      },
    );
    if (supported) return text;
  }
  // Preserve browser-local display for custom Django format codes we cannot render.
  return date.toLocaleString(locale, { dateStyle: "medium", timeStyle: "short" });
}

document.addEventListener("DOMContentLoaded", showDatesInBrowserTimezone);
