<script lang="ts">
	import { ChartNoAxesColumnIncreasing } from '@lucide/svelte';

	type Day = { date: string; tasks: number; completed: number; failed: number };
	let {
		days,
		period,
		onchange,
		loading = false
	}: {
		days: Day[];
		period: number;
		onchange: (value: number) => void;
		loading?: boolean;
	} = $props();

	const series = [
		{ key: 'tasks', label: 'Submitted', color: 'var(--violet)' },
		{ key: 'completed', label: 'Completed', color: 'var(--teal)' },
		{ key: 'failed', label: 'Failed', color: 'var(--rose)' }
	] as const;
	const dateFormat = new Intl.DateTimeFormat('en', {
		month: 'short',
		day: 'numeric',
		timeZone: 'UTC'
	});
	let maxValue = $derived(Math.max(0, ...days.flatMap((day) => series.map((s) => day[s.key]))));
	let step = $derived(Math.max(1, Math.ceil(maxValue / 4)));
	const lines = [4, 3, 2, 1, 0];
	let selected = $state<string | null>(null);
	let active = $derived(days.find((day) => day.date === selected));
</script>

<section class="mon-panel chart-panel">
	<div class="mon-panel-head">
		<h2><ChartNoAxesColumnIncreasing />Task activity</h2>
		<div class="periods" aria-label="Activity time range" role="group">
			{#each [7, 14, 30] as option (option)}
				<button
					type="button"
					aria-pressed={period === option}
					onclick={() => {
						selected = null;
						onchange(option);
					}}
				>
					{option}d
				</button>
			{/each}
		</div>
	</div>
	<div class="chart-legend">
		{#each series as item (item.key)}
			<span><i style:background={item.color}></i>{item.label}</span>
		{/each}
		<span class="chart-zone">UTC</span>
	</div>
	<div class="chart" aria-label={'Task activity over ' + period + ' days'}>
		<div class="grid-lines" aria-hidden="true">
			{#each lines as n (n)}<div><span>{step * n}</span><i></i></div>{/each}
		</div>
		<div class="bars">
			{#each days as day (day.date)}
				<button
					class="day-column"
					type="button"
					aria-label={day.date +
						', ' +
						day.tasks +
						' submitted, ' +
						day.completed +
						' completed, ' +
						day.failed +
						' failed'}
					onmouseenter={() => (selected = day.date)}
					onmouseleave={() => (selected = null)}
					onfocus={() => (selected = day.date)}
					onblur={() => (selected = null)}
					onclick={() => (selected = selected === day.date ? null : day.date)}
				>
					{#each series as item (item.key)}
						<i style:height={(100 * day[item.key]) / (step * 4) + '%'} style:background={item.color}
						></i>
					{/each}
				</button>
			{/each}
		</div>
		{#if active}
			<div class="chart-tip">
				{dateFormat.format(new Date(active.date + 'T00:00:00Z'))} · {active.tasks} submitted · {active.completed}
				completed · {active.failed} failed
			</div>
		{:else if loading && !days.length}
			<span class="plot-message">Loading activity…</span>
		{:else if days.length && !maxValue}
			<span class="plot-message">No activity in this period</span>
		{/if}
		<div class="labels">
			{#each days as day, i (day.date)}
				{#if i === 0 || i === days.length - 1 || (i % Math.ceil(days.length / 6) === 0 && days.length - 1 - i >= Math.ceil(days.length / 8))}
					<span style:left={(100 * (i + 0.5)) / days.length + '%'}>
						{dateFormat.format(new Date(day.date + 'T00:00:00Z'))}
					</span>
				{/if}
			{/each}
		</div>
	</div>
</section>

<style>
	.chart-zone {
		margin-left: auto;
	}
	.chart-panel {
		display: flex;
		flex-direction: column;
	}
	.periods {
		display: flex;
		align-items: center;
		gap: 2px;
		padding: 3px;
		border: 1px solid var(--edge);
		border-radius: 7px;
		background: var(--background);
	}
	.periods button {
		color: var(--quiet);
		font-size: 11px;
		font-weight: 550;
		padding: 3px 8px;
		cursor: pointer;
		border-radius: 4px;
	}
	.periods button[aria-pressed='true'] {
		color: var(--ink);
		background: var(--muted);
		box-shadow: 0 1px 3px #0001;
	}
	.chart-legend {
		display: flex;
		gap: 15px;
		padding: 0 20px;
		color: var(--quiet);
	}
	.chart-legend span {
		display: flex;
		align-items: center;
		gap: 6px;
		font-size: 11px;
	}
	.chart-legend i {
		width: 7px;
		height: 7px;
		border-radius: 2px;
	}
	.chart {
		position: relative;
		height: 176px;
		margin: 18px 20px 14px 16px;
		flex: 1;
		min-height: 165px;
	}
	.grid-lines {
		display: flex;
		flex-direction: column;
		justify-content: space-between;
		position: absolute;
		inset: 0 0 24px;
	}
	.grid-lines div {
		display: flex;
		align-items: center;
		gap: 8px;
		height: 0;
	}
	.grid-lines span,
	.labels {
		color: var(--quiet);
		font-family: ui-monospace, monospace;
		font-size: 10px;
		font-variant-numeric: tabular-nums;
	}
	.grid-lines span {
		width: 24px;
		text-align: right;
	}
	.grid-lines i {
		flex: 1;
		border-top: 1px dashed var(--edge);
	}
	.bars,
	.labels {
		position: absolute;
		left: 32px;
		right: 0;
	}
	.bars {
		display: flex;
		top: 0;
		bottom: 24px;
	}
	.day-column {
		flex: 1;
		min-width: 0;
		padding: 0 1.2%;
		display: flex;
		align-items: flex-end;
		justify-content: center;
		gap: 1px;
		border: none;
		background: none;
		cursor: crosshair;
	}
	.day-column i {
		display: block;
		min-width: 0;
		max-width: 9px;
		flex: 1;
		border-radius: 2px 2px 0 0;
	}
	.day-column:hover,
	.day-column:focus-visible {
		background: color-mix(in srgb, var(--violet) 6%, transparent);
	}
	.labels {
		bottom: 7px;
		height: 8px;
	}
	.labels span {
		position: absolute;
		transform: translateX(-50%);
		white-space: nowrap;
	}
	.plot-message,
	.chart-tip {
		position: absolute;
		top: 47%;
		left: 54%;
		transform: translate(-50%, -50%);
		color: var(--quiet);
		border: 1px solid var(--edge);
		border-radius: 6px;
		background: var(--surface);
		padding: 4px 8px;
		text-align: center;
		font-size: 11px;
		pointer-events: none;
	}
	.chart-tip {
		color: var(--ink);
		width: max-content;
		max-width: 80%;
	}
	@media (max-width: 500px) {
		.chart {
			margin-right: 12px;
		}
		.chart-legend {
			padding-left: 15px;
		}
	}
</style>
