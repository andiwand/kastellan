/** "empty in about 3 weeks": as exact as a forecast from a few levels is; '' without one. */
export function emptyIn(days: number | null): string {
	if (days == null) return '';
	const [n, unit] =
		days < 14 ? [days, 'day'] : days < 60 ? [days / 7, 'week'] : [days / 30, 'month'];
	const whole = Math.max(1, Math.round(n));
	return `empty in about ${whole} ${unit}${whole === 1 ? '' : 's'}`;
}

/** Firmware older than five years: worth a look for a newer one (nothing says whether there is
 * one: no source knows printers' firmware). */
export function oldFirmware(date: string, now: number): boolean {
	return now - Date.parse(date) > 5 * 365.25 * 86400_000;
}
