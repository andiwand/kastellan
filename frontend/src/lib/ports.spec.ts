import { expect, it } from 'vitest';
import type { Device, EthernetPort } from './api';
import { areaOf } from './attention';
import { presentOf, sourcesOf } from './devicePage';
import { configuredText, speedText } from './ports';
import { portState } from './states';

const port = (more: Partial<EthernetPort> = {}) =>
	({ id: '1', up: true, enabled: true, slow: false, errors: 0, ...more }) as EthernetPort;
const device = (more: Partial<Device> = {}) =>
	({
		id: 'sw',
		name: 'Switch',
		host: 'sw',
		kind: 'switch',
		tags: [],
		checks: [],
		...more
	}) as Device;

it('says how a port links', () => {
	expect(portState(port()).word).toBe('Linked');
	expect(portState(port({ slow: true, errors: 90 }))).toMatchObject({
		word: 'Slow',
		tone: 'warning'
	});
	expect(portState(port({ errors: 90 })).word).toBe('Errors');
	expect(portState(port({ up: false }))).toEqual({ word: 'No link', tone: 'neutral' });
	expect(portState(port({ up: false, enabled: false })).word).toBe('Disabled');
});

it('writes speeds as people do', () => {
	expect([100, 1000, 2500].map(speedText)).toEqual(['100 Mbit/s', '1 Gbit/s', '2.5 Gbit/s']);
	expect(configuredText('auto')).toBe('Automatic');
	expect(configuredText('100 half')).toBe('100 Mbit/s, half duplex');
	expect(configuredText(null)).toBeNull();
});

it('shows the ports in the network section, where their issues lead', () => {
	expect(areaOf('link:sw:2:slow')).toBe('network');
	expect(presentOf(device({ ports: [port()] }))).toContain('network');
	expect(presentOf(device({ ports: null }))).not.toContain('network');
	expect(sourcesOf(device({ easysmart: true, switch_error: 'no answer' }))[0].error).toBe(
		'no answer'
	);
});
