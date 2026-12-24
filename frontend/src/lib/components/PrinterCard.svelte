<script lang="ts">
	import { more, type Device, type PrinterReading, type PrinterSupply } from '#lib/api.js';
	import { store } from '#lib/state.svelte.js';
	import { ago, date } from '#lib/format.js';
	import { printerState, toneColor } from '#lib/states.js';
	import { emptyIn, oldFirmware } from '#lib/printer.js';
	import KeyValues, { type KeyValue } from './ui/KeyValues.svelte';
	import StateBadge from './ui/StateBadge.svelte';

	/** A printer's page: how it is and why it doesn't print, its ink or toner with when each runs
	 * out, its pages, and what is worth fixing on it (no admin password, old firmware). */
	let {
		device,
		printer,
		canIdentify = false
	}: { device: Device; printer: PrinterReading; canIdentify?: boolean } = $props();

	const answers = $derived(!device.printer_error);
	const how = $derived(printerState(printer, answers));

	let busy = $state(false);
	let note = $state<string | null>(null);
	async function identify() {
		busy = true;
		note = null;
		try {
			await more.identifyPrinter(device.id);
			note = 'It should blink or beep now.';
		} catch (e) {
			note = (e as Error).message;
		} finally {
			busy = false;
		}
	}

	// Calm while there is enough; the tone of a problem when there isn't.
	const fill = (s: PrinterSupply) =>
		s.empty ? toneColor.critical.fill : s.low ? toneColor.warning.fill : 'var(--good-soft)';
	const under = (s: PrinterSupply) =>
		[
			s.empty && s.level ? 'reported empty' : '',
			s.empty ? '' : emptyIn(s.days_left),
			s.takes.length ? `takes ${s.takes.join(' or ')}` : ''
		]
			.filter(Boolean)
			.join(' · ');

	const facts = $derived.by((): KeyValue[] => {
		const list: KeyValue[] = [];
		if (printer.pages != null)
			list.push({
				label: 'Pages printed',
				value: printer.pages.toLocaleString('en'),
				hint: printer.pages_month != null ? `about ${printer.pages_month} a month` : undefined
			});
		if (printer.jobs) list.push({ label: 'Jobs waiting', value: printer.jobs });
		if (printer.firmware_date)
			list.push({
				label: 'Firmware from',
				value: date(printer.firmware_date),
				hint: oldFirmware(printer.firmware_date, store.now)
					? 'old: look for a newer one at its maker'
					: undefined
			});
		if (printer.password_set != null)
			list.push({
				label: 'Admin password',
				value: printer.password_set ? 'Set' : 'Not set',
				hint: printer.password_set
					? undefined
					: 'anyone on the network can change its settings; set one on its web page'
			});
		return list;
	});
</script>

<div class="card p-5">
	<div class="flex flex-wrap items-center justify-between gap-2">
		<p class="flex flex-wrap items-center gap-2 text-sm">
			<StateBadge state={how} />
			{#if answers && printer.why}<span>{printer.why}</span>{/if}
		</p>
		<div class="flex items-center gap-3 text-xs text-muted">
			{#if device.printer_checked}<span>
					{answers ? 'read' : 'as it was'}
					{ago(device.printer_checked, store.now)}
				</span>{/if}
			{#if canIdentify && printer.identify && answers}
				<button
					class="btn btn-sm"
					title="It blinks or beeps, to tell which one it is"
					disabled={busy}
					onclick={identify}
				>
					Identify
				</button>
			{/if}
		</div>
	</div>
	{#if note}<p class="mt-2 text-xs text-muted" role="status">{note}</p>{/if}

	{#if printer.supplies.length}
		<ul class="mt-4 grid gap-x-8 gap-y-4 sm:grid-cols-2" class:opacity-60={!answers}>
			{#each printer.supplies as s (s.id)}
				<li>
					<div class="flex min-h-6 items-center justify-between gap-3 text-cell">
						<span class="flex min-w-0 items-center gap-2">
							<span class="flex shrink-0 overflow-hidden rounded-full border border-line-strong">
								{#each s.colors as c, i (i)}
									<span
										class="block h-2.5 {s.colors.length > 1 ? 'w-1.5' : 'w-2.5'}"
										style:background={c}
									></span>
								{/each}
							</span>
							<span class="truncate">{s.name}</span>
							{#if s.empty}<StateBadge word="Empty" tone="critical" />
							{:else if s.low}<StateBadge word="Low" tone="warning" />{/if}
						</span>
						<span class="tabular shrink-0">
							{#if s.level != null}{s.level} %{:else}<span class="text-faint">
									{s.waste ? 'waste tank' : 'level not told'}
								</span>{/if}
						</span>
					</div>
					{#if s.level != null}
						<div class="mt-1.5 h-2 overflow-hidden rounded-full bg-surface-2">
							<div
								class="h-full rounded-full"
								style:width="{Math.max(2, s.level)}%"
								style:background={fill(s)}
							></div>
						</div>
					{/if}
					{#if under(s)}<p class="mt-1 text-meta text-faint">{under(s)}</p>{/if}
				</li>
			{/each}
		</ul>
	{:else}
		<p class="mt-3 text-sm text-muted">It doesn't say how much ink or toner it has.</p>
	{/if}

	{#if facts.length}
		<div class="mt-4 border-t border-line"><KeyValues items={facts} bare /></div>
	{/if}
</div>
