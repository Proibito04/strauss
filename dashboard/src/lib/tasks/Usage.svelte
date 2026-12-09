<script lang="ts">
	import { ChartColumn } from '@lucide/svelte';
	import { monitor } from '#lib/monitor.svelte.js';
	import { formatDuration, formatTime } from '#lib/format.js';
	import Pager from './Pager.svelte';
	import type { UsagePage } from './types';
	let { taskId }: { taskId: string } = $props();
	let offset = $state(0);
	const limit = 15;
	const ledger = monitor<UsagePage>(
		() =>
			'/api/usage?' +
			new URLSearchParams({ task_id: taskId, limit: String(limit), offset: String(offset) })
	);
	const counterNames: Record<string, string> = {
		input_tokens: 'Input',
		output_tokens: 'Output',
		cached_input_tokens: 'Cached input',
		cache_write_tokens: 'Cache writes',
		reasoning_tokens: 'Reasoning',
		total_tokens: 'Total'
	};
</script>

<section class="task-panel">
	<div class="task-panel-heading">
		<ChartColumn size={16} />
		<h2>Usage by call</h2>
	</div>
	{#if ledger.error}<p class="task-notice" role="alert">
			{ledger.error} <button type="button" onclick={() => ledger.refresh()}>Retry</button>
		</p>{/if}
	{#if ledger.data}
		<div class="usage-budget">
			<span>
				<strong>{ledger.data.total_calls}</strong> recorded {ledger.data.total_calls === 1
					? 'call'
					: 'calls'}
			</span>
			<span>
				<strong>{ledger.data.budget.calls_used}/{ledger.data.budget.max_calls}</strong> calls reserved
			</span>
		</div>
		{#if ledger.data.calls.length}
			<ul class="usage-calls">
				{#each ledger.data.calls as call (call.id)}
					<li>
						<header>
							<strong>{call.agent}</strong><code>{call.model}</code><time
								datetime={call.created_at}
							>
								{formatTime(call.created_at)}
							</time>
						</header>
						<div class="task-footnote">
							<span>{call.mode}</span><span>{formatDuration(call.duration_seconds)}</span><span>
								Exit {call.exit_code}
							</span>{#if call.timed_out}<span>Timed out</span>{/if}
						</div>
						{#if call.usage}
							<dl class="call-metrics">
								{#each Object.entries(counterNames) as [key, label] (key)}
									<dt>{label}</dt>
									<dd>{call.usage[key] == null ? '—' : call.usage[key].toLocaleString()}</dd>
								{/each}
							</dl>
						{:else}<p class="task-quiet inline">The provider did not report token counts.</p>{/if}
					</li>
				{/each}
			</ul>
			{#if offset > 0 || ledger.data.next_offset !== null}
				<Pager
					label={'Calls ' +
						(offset + 1) +
						'–' +
						(offset + ledger.data.calls.length) +
						' of ' +
						ledger.data.total_calls}
					previous={offset
						? () => {
								offset = Math.max(0, offset - limit);
							}
						: null}
					next={ledger.data.next_offset !== null
						? () => {
								if (ledger.data?.next_offset != null) offset = ledger.data.next_offset;
							}
						: null}
				/>
			{/if}
		{:else}<p class="task-quiet">No calls recorded for this task.</p>{/if}
	{:else if !ledger.error}<p class="task-quiet" role="status">Loading usage…</p>{/if}
</section>
