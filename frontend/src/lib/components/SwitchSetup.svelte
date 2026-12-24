<script lang="ts">
	import SetupCard from './SetupCard.svelte';
	import { more } from '#lib/api.js';
	import { store } from '#lib/state.svelte.js';

	/** Kastellan's login on a TP-Link Easy Smart switch: the switch's one admin login, kept in the
	 * key ring. It says plainly what that means: no HTTPS, no read-only user. */
	let { device, canSetUp }: { device: string; canSetUp: boolean } = $props();

	const dev = $derived(store.byId.get(device));
	let port = $state(80);
	let user = $state('admin');
	let password = $state('');
	let understood = $state(false);
	let error = $state<string | null>(null);
	let done = $state<string | null>(null);
	let busy = $state(false);

	async function save(e: SubmitEvent) {
		e.preventDefault();
		busy = true;
		error = done = null;
		try {
			const r = await more.switchSetup(device, { user, password, port });
			done = `Set up: ${r.model ?? 'the switch'}, ${r.ports} ports, firmware ${r.firmware ?? '?'}.`;
			password = '';
			await store.refresh();
		} catch (err) {
			error = (err as Error).message;
		} finally {
			busy = false;
		}
	}
	async function remove() {
		error = done = null;
		try {
			await more.switchRemove(device);
			done = 'Removed, and its password with it.';
			await store.refresh();
		} catch (e) {
			error = (e as Error).message;
		}
	}
	const input =
		'h-9 w-full rounded-lg border border-line bg-surface px-3 text-sm outline-none focus:border-accent';
</script>

<SetupCard
	title="TP-Link switch login"
	about="For TP-Link Easy Smart switches (TL-SG105E, TL-SG108E, TL-SG108PE and the like): each port's speed, link and bad packets, model and firmware. Read only."
	stage={dev?.easysmart ? 'set' : 'available'}
>
	<div class="mt-2 text-sm">
		<p>Before you do, know what these switches can't do:</p>
		<ul class="mt-2 list-disc space-y-2 pl-5">
			<li>
				There is one admin login and no read-only user. Kastellan only reads, but the password it
				keeps can change everything on the switch. Use one that you use nowhere else.
			</li>
			<li>
				There is no HTTPS: the password crosses your network unencrypted each time, about every 15
				minutes.
			</li>
			<li>
				Older firmware remembers who is signed in by address. While Kastellan reads (a few seconds),
				anything else on the hub's address could open the switch too. Kastellan signs out after each
				reading.
			</li>
			<li>
				The switch may allow one session at a time: if it signs you out while you change something
				there, that may have been Kastellan reading.
			</li>
		</ul>
	</div>
	<form class="mt-4 flex flex-col gap-3" onsubmit={save}>
		<div class="grid gap-3 sm:grid-cols-[1fr_8rem]">
			<label class="flex flex-col gap-1 text-xs font-medium text-muted">
				User
				<input class={input} bind:value={user} autocomplete="off" maxlength="32" required />
			</label>
			<label class="flex flex-col gap-1 text-xs font-medium text-muted">
				HTTP port
				<input class={input} type="number" min="1" max="65535" bind:value={port} required />
			</label>
		</div>
		<label class="flex flex-col gap-1 text-xs font-medium text-muted">
			Password (kept in Kastellan's key ring)
			<input
				class={input}
				type="password"
				bind:value={password}
				autocomplete="new-password"
				maxlength="64"
				required
			/>
		</label>
		<label class="flex items-center gap-2 text-sm">
			<input type="checkbox" bind:checked={understood} /> I understand, use this login.
		</label>
		{#if error}<p class="text-xs" style:color="var(--critical-text)">{error}</p>{/if}
		{#if done}<p class="text-xs" style:color="var(--good-text)">{done}</p>{/if}
		<div class="flex flex-wrap gap-2">
			<button
				class="btn btn-primary btn-sm"
				disabled={!canSetUp || !understood || !password || !user || busy}
				title={canSetUp ? '' : 'Sign in first (sign-in must be on)'}
			>
				{busy ? 'Reading the switch…' : dev?.easysmart ? 'Save the new login' : 'Set it up'}
			</button>
			{#if dev?.easysmart && canSetUp}
				<button type="button" class="btn btn-sm" onclick={remove}>Remove Kastellan's login</button>
			{/if}
		</div>
	</form>
</SetupCard>
