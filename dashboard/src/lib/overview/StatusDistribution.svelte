<script lang="ts">
	import { ChartPie } from '@lucide/svelte';
	import { formatCount } from '#lib/format.js';
	import { waitingStatuses } from '#lib/tasks/types.js';
	let { counts }: { counts: Record<string, number> | null } = $props();
	const groups = [
		{ label: 'Running', keys: ['running'], color: 'var(--violet)' },
		{ label: 'Queued', keys: waitingStatuses, color: 'var(--blue)' },
		{ label: 'In review', keys: ['awaiting_review'], color: 'var(--amber)' },
		{ label: 'Completed', keys: ['approved', 'integrated'], color: 'var(--teal)' },
		{ label: 'Stopped', keys: ['failed', 'cancelled'], color: 'var(--rose)' }
	];
	let rows = $derived(
		groups.map((group) => ({
			...group,
			value: group.keys.reduce((n, k) => n + (counts?.[k] ?? 0), 0)
		}))
	);
	let total = $derived(rows.reduce((n, row) => n + row.value, 0));
	let gradient = $derived.by(() => {
		if (!total) return 'var(--muted)';
		let end = 0;
		const stops: string[] = [];
		for (const row of rows.filter((r) => r.value > 0)) {
			const start = end;
			end += (row.value / total) * 100;
			stops.push(row.color + ' ' + start + '% ' + end + '%');
		}
		return 'conic-gradient(' + stops.join(', ') + ')';
	});
</script>

<section class="mon-panel distribution">
	<div class="mon-panel-head"><h2><ChartPie />Task distribution</h2></div>
	<div class="distribution-body">
		<div class="ring" style:background={gradient}>
			<div><strong>{counts ? formatCount(total) : '—'}</strong><span>Total tasks</span></div>
		</div>
		<ul>
			{#each rows as row (row.label)}
				<li>
					<span class="dot" style:background={row.color}></span><span>{row.label}</span><strong>
						{counts ? formatCount(row.value) : '—'}
					</strong>
				</li>
			{/each}
		</ul>
	</div>
</section>

<style>
	.distribution {
		display: flex;
		flex-direction: column;
	}
	.distribution-body {
		flex: 1;
		display: flex;
		justify-content: space-evenly;
		align-items: center;
		flex-wrap: wrap;
		gap: 16px;
		padding: 10px 18px 22px;
	}
	.ring {
		width: 114px;
		height: 114px;
		flex: none;
		border-radius: 50%;
		padding: 11px;
	}
	.ring > div {
		display: flex;
		flex-direction: column;
		align-items: center;
		justify-content: center;
		width: 100%;
		height: 100%;
		border-radius: 50%;
		background: var(--surface);
	}
	.ring strong {
		font-size: 27px;
		letter-spacing: -0.06em;
		line-height: 1.2;
		font-weight: 580;
	}
	.ring span,
	ul {
		color: var(--quiet);
		font-size: 11px;
	}
	ul {
		list-style: none;
		margin: 0;
		padding: 0;
		min-width: 105px;
		flex: 1;
		max-width: 220px;
	}
	li {
		display: flex;
		gap: 7px;
		align-items: center;
		padding: 3px 0;
	}
	li strong {
		margin-left: auto;
		color: var(--ink);
		font-family: ui-monospace, monospace;
	}
	.dot {
		border-radius: 50%;
		width: 7px;
		height: 7px;
		flex: none;
	}
</style>
