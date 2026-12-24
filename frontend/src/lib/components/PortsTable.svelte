<script lang="ts">
	import { api, more, type Device, type EthernetPort } from '#lib/api.js';
	import { store } from '#lib/state.svelte.js';
	import { portState } from '#lib/states.js';
	import { configuredText, speedText, SPEEDS } from '#lib/ports.js';
	import Table, { type Column } from './ui/Table.svelte';
	import StateBadge from './ui/StateBadge.svelte';

	/** A switch's or an OpenWrt device's Ethernet ports: what hangs on each, how fast it links and
	 * its packets. An admin names them and sets the speed they should have (ports: in
	 * config.yaml); without one, the fastest seen counts. */
	let { device, ports }: { device: Device; ports: EthernetPort[] } = $props();

	const columns: Column<EthernetPort>[] = [
		{ key: 'port', label: 'Port', grow: true, cell: nameCell },
		{ key: 'state', label: 'State', cell: stateCell, width: '7rem' },
		{ key: 'speed', label: 'Speed', numeric: true, cell: speedCell },
		{
			key: 'configured',
			label: 'Set to',
			priority: 3,
			title: 'The speed set on the device itself',
			value: (p) => configuredText(p.configured)
		},
		{
			key: 'good',
			label: 'Packets',
			numeric: true,
			priority: 3,
			title: 'Good packets, both ways, since the device started',
			value: (p) => p.good?.toLocaleString('en')
		},
		{
			key: 'bad',
			label: 'Bad',
			numeric: true,
			priority: 2,
			title: 'Bad packets, both ways, since the device started',
			value: (p) => p.bad?.toLocaleString('en')
		}
	];
	const others = $derived((store.devices ?? []).filter((d) => d.id !== device.id));

	type Row = { id: string; name: string; device: string; speed: string };
	let rows = $state<Row[] | null>(null); // being changed
	let version = $state<string | null>(null);
	let error = $state<string | null>(null);
	let busy = $state(false);

	async function change() {
		error = null;
		version = null;
		rows = ports.map((p) => ({
			id: p.id,
			name: p.name,
			device: p.device ?? '',
			speed: p.wanted ? String(p.wanted) : ''
		}));
		try {
			version = (await api.deviceForm(device.id)).version ?? null;
		} catch (e) {
			error = (e as Error).message;
		}
	}
	async function save(e: SubmitEvent) {
		e.preventDefault();
		if (!rows || !version) return;
		busy = true;
		error = null;
		try {
			const said = rows.map((r) => [
				r.id,
				{ name: r.name.trim(), device: r.device || null, speed: r.speed ? Number(r.speed) : null }
			]);
			await more.setPorts(device.id, Object.fromEntries(said), version);
			await store.refresh();
			rows = null;
		} catch (e) {
			error = (e as Error).message;
		} finally {
			busy = false;
		}
	}
</script>

{#snippet nameCell(p: EthernetPort)}
	{@const on = p.device ? store.byId.get(p.device) : undefined}
	<span class="block truncate">
		<span class="font-mono">{p.id}</span>
		{#if on}<a class="ml-2 hover:underline" href="/devices/{on.id}">{p.name || on.name}</a>
		{:else if p.name}<span class="ml-2">{p.name}</span>{/if}
	</span>
{/snippet}
{#snippet stateCell(p: EthernetPort)}<StateBadge state={portState(p)} />{/snippet}
{#snippet speedCell(p: EthernetPort)}
	{#if p.speed}
		{speedText(p.speed)}{p.duplex === 'half' ? ', half duplex' : ''}
		{#if p.slow && p.expected}
			<span class="block text-meta text-muted">should be {speedText(p.expected)}</span>
		{/if}
	{:else}<span class="text-faint">–</span>{/if}
{/snippet}

<div class="mb-2 flex items-center justify-between gap-2">
	<h3 class="text-meta font-medium text-muted">Ethernet ports</h3>
	{#if store.editBlocked === null && !rows}
		<button class="btn btn-sm" onclick={change}>Name ports</button>
	{/if}
</div>
{#if rows}
	<form class="card p-4" onsubmit={save}>
		<p class="text-xs text-muted">
			What hangs on each port, and the speed it should link at. Automatic takes the fastest it was
			seen at; set the lower speed for a device that can't do more.
		</p>
		<div class="mt-3 flex flex-col gap-3">
			{#each rows as r (r.id)}
				<fieldset class="grid items-center gap-2 sm:grid-cols-[4rem_1fr_1fr_1fr]">
					<legend class="sr-only">Port {r.id}</legend>
					<span class="font-mono text-sm">{r.id}</span>
					<input
						class="input"
						aria-label="Name of port {r.id}"
						placeholder="Name"
						maxlength="64"
						bind:value={r.name}
					/>
					<select class="input" aria-label="Device on port {r.id}" bind:value={r.device}>
						<option value="">No device</option>
						{#each others as d (d.id)}<option value={d.id}>{d.name}</option>{/each}
					</select>
					<select class="input" aria-label="Speed of port {r.id}" bind:value={r.speed}>
						<option value="">Automatic</option>
						{#each SPEEDS as s (s)}<option value={String(s)}>{speedText(s)}</option>{/each}
					</select>
				</fieldset>
			{/each}
		</div>
		{#if error}<p class="mt-2 text-xs" style:color="var(--critical-text)">{error}</p>{/if}
		<div class="mt-3 flex gap-2">
			<button class="btn btn-sm btn-primary" disabled={busy || !version}>Save</button>
			<button type="button" class="btn btn-sm" onclick={() => (rows = null)}>Cancel</button>
		</div>
	</form>
{:else}
	<Table {columns} rows={ports} key={(p) => p.id} label="Ethernet ports" />
{/if}
