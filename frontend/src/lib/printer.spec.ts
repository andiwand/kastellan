import { expect, it } from 'vitest';
import type { Device, PrinterReading } from './api';
import { areaOf, hrefOf } from './attention';
import { presentOf, sourcesOf } from './devicePage';
import { emptyIn, oldFirmware } from './printer';
import { printerState } from './states';
import { statusOf } from './status';

const reading = (more: Partial<PrinterReading> = {}) =>
	({ state: 'idle', why: null, accepting: true, supplies: [], ...more }) as PrinterReading;
const device = (more: Partial<Device> = {}) =>
	({
		id: 'p',
		kind: 'printer',
		state: 'up',
		always_on: false,
		checks: [{}],
		printer: reading(),
		...more
	}) as Device;

it('shows a printer that cannot print as degraded, one that is off as offline', () => {
	const stopped = reading({ state: 'stopped', why: 'paper jam' });
	expect(statusOf(device())).toBe('up');
	expect(statusOf(device({ printer: stopped }))).toBe('degraded');
	expect(statusOf(device({ printer: stopped, state: 'down' }))).toBe('offline');
	// It stopped answering: what it said last is not how it is now.
	expect(statusOf(device({ printer: stopped, printer_error: 'no answer' }))).toBe('up');
});

it('has a word for each state', () => {
	expect(printerState(reading(), true).word).toBe('Ready');
	expect(printerState(reading({ state: 'stopped', why: 'paper jam' }), true)).toEqual({
		word: 'Stopped',
		tone: 'warning',
		title: 'paper jam'
	});
	expect(printerState(reading({ state: 'stopped' }), false).tone).toBe('neutral');
});

it('says when a supply runs out only when that is known', () => {
	expect(emptyIn(null)).toBe('');
	expect(emptyIn(0.3)).toBe('empty in about 1 day');
	expect(emptyIn(21)).toBe('empty in about 3 weeks');
	expect(emptyIn(120)).toBe('empty in about 4 months');
});

it('calls firmware old after five years', () => {
	const now = Date.parse('2026-12-23');
	expect(oldFirmware('2015-11-17', now)).toBe(true);
	expect(oldFirmware('2024-01-01', now)).toBe(false);
});

it('leads a printer issue to the printer section, which shows once it was read', () => {
	expect(hrefOf(areaOf('printer:p:supply:black-ink'), 'p')).toBe('/devices/p#printer');
	expect(presentOf(device())).toContain('printer');
	expect(presentOf(device({ printer: null }))).not.toContain('printer');
	expect(sourcesOf(device({ printer: null, printer_error: 'no answer' }))[0].error).toBe(
		'no answer'
	);
});
