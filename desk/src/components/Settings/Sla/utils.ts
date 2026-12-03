import { __ } from "@/translation";

export function formatTimeHMS(seconds) {
  const days = Math.floor(seconds / (3600 * 24));
  const hours = Math.floor((seconds % (3600 * 24)) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainingSeconds = Math.floor(seconds % 60);

  return [
    days > 0 && (days === 1 ? __("1 day") : __("{0} days", days)),
    hours > 0 && (hours === 1 ? __("1 hour") : __("{0} hours", hours)),
    minutes > 0 && (minutes === 1 ? __("1 minute") : __("{0} minutes", minutes)),
    remainingSeconds > 0 &&
      (remainingSeconds === 1 ? __("1 second") : __("{0} seconds", remainingSeconds)),
  ].filter(Boolean).join(" ");
}
