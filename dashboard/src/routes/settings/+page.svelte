<script lang="ts">
	import {
		Boxes,
		Cpu,
		FolderGit2,
		ShieldCheck,
		SlidersHorizontal,
		Timer,
		RotateCcw
	} from '@lucide/svelte';
	import { monitor } from '#lib/monitor.svelte.js';
	import { formatCount, formatDuration } from '#lib/format.js';
	import '#lib/overview/views.css';

	type Settings = {
		claude_model: string | null;
		max_workers: number;
		timeout_seconds: number;
		max_corrections: number;
		worktree_root: string;
		permission_mode: string;
	};
	const settings = monitor<Settings>(() => '/api/settings', 15000);
	let rows = $derived(
		settings.data
			? [
					{
						icon: Cpu,
						label: 'Claude implementation model',
						value: settings.data.claude_model ?? 'CLI default'
					},
					{
						icon: ShieldCheck,
						label: 'Claude permission mode',
						value: settings.data.permission_mode
					},
					{
						icon: Boxes,
						label: 'Concurrent implementation workers',
						value: formatCount(settings.data.max_workers)
					},
					{
						icon: Timer,
						label: 'Attempt timeout',
						value: formatDuration(settings.data.timeout_seconds)
					},
					{
						icon: RotateCcw,
						label: 'Maximum correction attempts',
						value: formatCount(settings.data.max_corrections)
					},
					{ icon: FolderGit2, label: 'Worktree storage', value: settings.data.worktree_root }
				]
			: []
	);
</script>

<svelte:head><title>Settings · Strauss</title></svelte:head>
<div class="mon-view">
	<header class="mon-heading"><h1>Settings</h1></header>
	{#if settings.error}<div class="mon-error" role="alert">
			{settings.error}<button type="button" onclick={settings.refresh}>Retry</button>
		</div>{/if}
	<section class="mon-panel">
		<div class="mon-panel-head">
			<h2><SlidersHorizontal />Execution settings</h2>
			<span class="readonly">Read-only</span>
		</div>
		{#if settings.data}
			<dl>
				{#each rows as row (row.label)}
					<div>
						<dt><row.icon size={16} />{row.label}</dt>
						<dd>{row.value}</dd>
					</div>
				{/each}
			</dl>
		{:else}
			<div class="mon-empty">
				<strong>{settings.error ? 'Settings unavailable' : 'Loading settings…'}</strong>
			</div>
		{/if}
	</section>
</div>

<style>
	.readonly {
		color: var(--quiet);
		font-size: 11px;
	}
	dl {
		margin: 0;
	}
	dl div {
		padding: 16px 21px;
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 16px;
		border-top: 1px solid var(--edge);
	}
	dt {
		display: flex;
		align-items: center;
		gap: 10px;
		font-size: 13px;
	}
	dt :global(svg) {
		color: var(--quiet);
		flex: none;
	}
	dd {
		color: var(--quiet);
		font-family: ui-monospace, monospace;
		text-align: right;
		font-size: 12px;
		margin: 0;
		overflow-wrap: anywhere;
	}
	@media (max-width: 500px) {
		dl div {
			align-items: flex-start;
			flex-direction: column;
			gap: 5px;
		}
		dd {
			padding-left: 26px;
			text-align: left;
		}
	}
</style>
