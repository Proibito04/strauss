<script lang="ts">
	import { FileDiff, FileText, GitCompareArrows, RotateCw } from '@lucide/svelte';
	import { monitor } from '#lib/monitor.svelte.js';
	import type { DiffPage } from './types';
	import Pager from './Pager.svelte';

	let { taskId }: { taskId: string } = $props();
	let offsets = $state([0]);
	let fileOffsets = $state([0]);
	let previousReview = $state('');
	const offset = $derived(offsets[offsets.length - 1]);
	const fileOffset = $derived(fileOffsets[fileOffsets.length - 1]);
	const patch = monitor<DiffPage>(
		() =>
			'/api/tasks/' +
			encodeURIComponent(taskId) +
			'/diff?' +
			new URLSearchParams({
				offset: String(offset),
				limit: '10000',
				file_offset: String(fileOffset),
				file_limit: '30'
			}),
		0
	);
	const changed = $derived(
		Boolean(previousReview && patch.data && patch.data.review_id !== previousReview)
	);
	function restart() {
		const alreadyFirst = offset === 0 && fileOffset === 0;
		offsets = [0];
		fileOffsets = [0];
		previousReview = '';
		if (alreadyFirst) patch.refresh();
	}
	function turn(kind: 'patch' | 'files', next: boolean) {
		const data = patch.data;
		if (!data) return;
		previousReview = data.review_id;
		if (kind === 'files') {
			if (!next) fileOffsets = fileOffsets.slice(0, -1);
			else if (data.next_file_offset !== null)
				fileOffsets = [...fileOffsets, data.next_file_offset];
		} else {
			if (!next) offsets = offsets.slice(0, -1);
			else if (data.next_offset !== null) offsets = [...offsets, data.next_offset];
		}
	}
	function lineClass(line: string) {
		if (/^(diff --git|index |\+\+\+ |--- |Binary files|new file mode|deleted file mode)/.test(line))
			return 'diff-meta';
		if (line.startsWith('@@')) return 'diff-hunk';
		if (line.startsWith('+')) return 'diff-add';
		if (line.startsWith('-')) return 'diff-remove';
		return '';
	}
</script>

<section class="task-panel">
	<div class="task-panel-heading">
		<FileDiff size={16} />
		<h2>{patch.data?.archived ? 'Approved snapshot diff' : 'Worktree diff'}</h2>
		<button
			class="task-control heading-action"
			type="button"
			aria-label="Refresh diff"
			title="Refresh diff"
			onclick={restart}
		>
			<RotateCw size={14} />
		</button>
	</div>
	{#if patch.error}
		<div class="task-empty" role="alert">
			<div class="empty-icon"><FileDiff size={22} /></div>
			<h3>Diff unavailable</h3>
			<p>{patch.error}</p>
			<button class="task-control" type="button" onclick={restart}>Try again</button>
		</div>
	{:else if !patch.data}
		<p class="task-quiet" role="status">Reading the diff…</p>
	{:else if changed}
		<p class="task-notice" role="status">
			The worktree changed between pages. <button type="button" onclick={restart}>
				Read the current diff
			</button>
		</p>
	{:else if !patch.data.changed_files.length && !patch.data.diff && offset === 0 && fileOffset === 0}
		<div class="task-empty">
			<div class="empty-icon"><GitCompareArrows size={22} /></div>
			<h3>No changes</h3>
			<p>The {patch.data.archived ? 'approved snapshot' : 'worktree'} matches its base commit.</p>
		</div>
	{:else}
		<div class="task-diff-grid">
			<aside class="diff-files" aria-label="Changed files">
				<h3>Changed files</h3>
				<ul>
					{#each patch.data.changed_files as name (name)}<li>
							<FileText size={13} /><code>{name}</code>
						</li>{/each}
				</ul>
				{#if fileOffset || patch.data.next_file_offset !== null}
					<Pager
						label={'Files ' +
							(fileOffset + 1) +
							'–' +
							(fileOffset + patch.data.changed_files.length)}
						previous={fileOffset ? () => turn('files', false) : null}
						next={patch.data.next_file_offset !== null ? () => turn('files', true) : null}
					/>
				{/if}
			</aside>
			<div class="diff-main">
				<div class="diff-caption">
					<span>Unified diff</span><code title={patch.data.worker_head}>
						{patch.data.worker_head.slice(0, 9)}
					</code>
				</div>
				<pre class="task-patch" aria-label="Git diff"><code
						>{#each patch.data.diff.split('\n') as line, index (index)}<span class={lineClass(line)}
								>{line || ' '}</span
							>{/each}</code
					></pre>
				{#if offset || patch.data.next_offset !== null}
					<Pager
						label={'Patch page ' + offsets.length}
						previous={offset ? () => turn('patch', false) : null}
						next={patch.data.next_offset !== null ? () => turn('patch', true) : null}
					/>
				{/if}
			</div>
		</div>
	{/if}
</section>
