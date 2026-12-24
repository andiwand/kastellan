/** Ethernet ports (links.py): speeds in words. */

export const SPEEDS = [10, 100, 1000, 2500, 5000, 10000];

/** "1 Gbit/s", "100 Mbit/s". */
export const speedText = (mbit: number) =>
	mbit >= 1000 ? `${mbit / 1000} Gbit/s` : `${mbit} Mbit/s`;

/** What a port is set to on the device: "auto", "100 full" → "Automatic", "100 Mbit/s". */
export function configuredText(c: string | null): string | null {
	if (!c) return null;
	if (c === 'auto') return 'Automatic';
	const [speed, duplex] = c.split(' ');
	return speedText(Number(speed)) + (duplex === 'half' ? ', half duplex' : '');
}
