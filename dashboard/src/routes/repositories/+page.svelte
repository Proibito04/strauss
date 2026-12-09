<script lang="ts">
	import { ArrowRight, FolderGit2, FolderOpen, GitBranch } from '@lucide/svelte';
	import { monitor } from '#lib/monitor.svelte.js';
	import { formatCount, repoName } from '#lib/format.js';
	import Pager from '#lib/overview/Pager.svelte';
	import '#lib/overview/views.css';

	type Repository = { repository: string; tasks: number; active_tasks: number; worktrees: number };
	type Listing = {
		repositories: Repository[];
		offset: number;
		next_offset: number | null;
		limit: number;
	};
	let offset = $state(0);
	const repos = monitor<Listing>(() => '/api/repositories?limit=20&offset=' + offset);
</script>

<svelte:head><title>Repositories · Strauss</title></svelte:head>
<div class="mon-view">
	<header class="mon-heading"><h1>Repositories</h1></header>
	{#if repos.error}<div class="mon-error" role="alert">
			{repos.error}<button type="button" onclick={repos.refresh}>Retry</button>
		</div>{/if}
	<section class="mon-panel">
		<div class="mon-panel-head"><h2><FolderGit2 />Tracked repositories</h2></div>
		{#if repos.data?.repositories.length}
			<div class="mon-table-wrap">
				<table class="mon-table">
					<thead>
						<tr>
							<th>Repository</th><th>Tasks</th><th>Active tasks</th><th>Assigned worktrees</th><th>
								<span class="sr-only">Links</span>
							</th>
						</tr>
					</thead>
					<tbody>
						{#each repos.data.repositories as r (r.repository)}
							<tr>
								<td>
									<div class="repo-row">
										<GitBranch size={16} />
										<div>
											<a href={'/tasks?repository=' + encodeURIComponent(r.repository)}>
												{repoName(r.repository)}
											</a>
											<span class="mon-mono">{r.repository}</span>
										</div>
									</div>
								</td>
								<td>{formatCount(r.tasks)}</td><td>{formatCount(r.active_tasks)}</td><td>
									{formatCount(r.worktrees)}
								</td>
								<td>
									<a
										class="mon-link"
										href={'/usage?repository=' + encodeURIComponent(r.repository)}
									>
										Usage <ArrowRight size={12} />
									</a>
								</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{:else}
			<div class="mon-empty">
				<FolderOpen /><strong>
					{repos.loading && !repos.data
						? 'Loading repositories…'
						: repos.error
							? 'Repositories unavailable'
							: 'No repositories yet'}
				</strong>
				{#if repos.data && !repos.error}<span>
						A repository appears here after its first implementation task.
					</span>{/if}
			</div>
		{/if}
		{#if repos.data}<Pager
				{offset}
				next={repos.data.next_offset}
				limit={20}
				change={(value) => (offset = value)}
			/>{/if}
	</section>
</div>

<style>
	.repo-row {
		display: flex;
		align-items: center;
		gap: 12px;
	}
	.repo-row :global(svg) {
		color: var(--violet);
		flex: none;
	}
	.repo-row a {
		font-weight: 580;
	}
	.repo-row span {
		display: block;
		font-size: 11px;
		color: var(--quiet);
		margin-top: 3px;
		overflow-wrap: anywhere;
	}
</style>
