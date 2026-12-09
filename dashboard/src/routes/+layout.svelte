<script lang="ts">
	import './layout.css';
	import { page } from '$app/state';
	import { onMount } from 'svelte';
	import {
		Activity,
		ChartColumn,
		ChevronRight,
		FolderGit2,
		LayoutDashboard,
		ListTodo,
		LockKeyhole,
		Moon,
		Settings2,
		SquareTerminal,
		Sun
	} from '@lucide/svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { monitor } from '#lib/monitor.svelte.js';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();
	const links = [
		{ href: '/', label: 'Overview', icon: LayoutDashboard },
		{ href: '/tasks', label: 'Tasks', icon: ListTodo },
		{ href: '/repositories', label: 'Repositories', icon: FolderGit2 },
		{ href: '/usage', label: 'Usage', icon: ChartColumn }
	];
	const settings = { href: '/settings', label: 'Settings', icon: Settings2 };
	const service = monitor<{ status: string }>(() => '/api/health');
	let dark = $state(true);
	const section = $derived(
		[...links, settings].find((item) => active(item.href))?.label ?? 'Workspace'
	);
	function active(href: string) {
		const path = page.url.pathname;
		return href === '/' ? path === href : path === href || path.startsWith(href + '/');
	}
	onMount(() => {
		dark = document.documentElement.classList.contains('dark');
	});
	function toggleTheme() {
		dark = !dark;
		document.documentElement.classList.toggle('dark', dark);
		try {
			localStorage.setItem('strauss-theme', dark ? 'dark' : 'light');
		} catch {
			/* Session-only theme. */
		}
	}
</script>

<svelte:head>
	<title>{section} · Strauss</title>
	<meta name="description" content="Monitor local agent tasks, usage and Git changes." />
	<link rel="icon" href="/strauss.svg" type="image/svg+xml" />
</svelte:head>

<a class="skip" href="#content">Skip to content</a>
<div class="console">
	<aside class="rail" aria-label="Workspace sidebar">
		<a href="/" class="brand" aria-label="Strauss overview">
			<img src="/strauss.svg" alt="" width="34" height="34" />
			<span><strong>Strauss</strong><small>Agent orchestrator</small></span>
		</a>
		<nav class="rail-nav" aria-label="Main navigation">
			<div class="nav-group">Workspace</div>
			{#each links as item (item.href)}
				<a
					href={item.href}
					class={{ active: active(item.href) }}
					aria-current={active(item.href) ? 'page' : undefined}
				>
					<item.icon size={17} strokeWidth={1.7} />{item.label}
				</a>
			{/each}
			<div class="nav-group system">System</div>
			<a
				href={settings.href}
				class={{ active: active(settings.href) }}
				aria-current={active(settings.href) ? 'page' : undefined}
			>
				<settings.icon size={17} strokeWidth={1.7} />{settings.label}
			</a>
		</nav>
		<div class="service">
			<div class="service-icon"><Activity size={17} strokeWidth={1.7} /></div>
			<div>
				<strong>Local service</strong><small>
					<i class={{ good: service.data?.status === 'ok' && !service.error, bad: !!service.error }}
					></i>
					{service.error
						? 'Unavailable'
						: service.data?.status === 'ok'
							? 'Connected'
							: 'Connecting'}
				</small>
			</div>
		</div>
	</aside>

	<div class="workspace">
		<header class="topbar">
			<div class="crumb">
				<SquareTerminal size={15} strokeWidth={1.6} /><span>Workspace</span><ChevronRight
					size={13}
				/><b>{section}</b>{#if page.params.id}<ChevronRight size={13} /><b class="task-crumb">
						{page.params.id}
					</b>{/if}
			</div>
			<div class="tools">
				<span class="readonly"><LockKeyhole size={12} />Read only</span><span class="divider"
				></span>
				<Button
					variant="ghost"
					size="icon-sm"
					onclick={toggleTheme}
					title={dark ? 'Switch to light mode' : 'Switch to dark mode'}
					aria-label={dark ? 'Switch to light mode' : 'Switch to dark mode'}
				>
					{#if dark}<Sun size={16} />{:else}<Moon size={16} />{/if}
				</Button>
			</div>
		</header>
		<main id="content">{@render children()}</main>
	</div>
</div>

<style>
	.console {
		min-height: 100dvh;
		display: grid;
		grid-template-columns: 215px minmax(0, 1fr);
	}
	.rail {
		position: sticky;
		top: 0;
		height: 100dvh;
		display: flex;
		flex-direction: column;
		border-right: 1px solid var(--border);
		background: var(--sidebar);
	}
	.brand {
		display: flex;
		align-items: center;
		gap: 11px;
		margin: 23px 20px 34px;
		width: fit-content;
		color: var(--foreground);
		text-decoration: none;
	}
	.brand strong,
	.brand small,
	.service strong,
	.service small {
		display: block;
	}
	.brand strong {
		font-size: 21px;
		line-height: 1.04;
		letter-spacing: -0.9px;
		font-weight: 680;
	}
	.brand small {
		font-size: 11px;
		color: var(--muted-foreground);
		margin-top: 4px;
	}
	.rail-nav {
		padding: 0 12px;
	}
	.nav-group {
		text-transform: uppercase;
		font-weight: 650;
		letter-spacing: 0.12em;
		font-size: 9.5px;
		color: var(--muted-foreground);
		margin: 0 11px 9px;
	}
	.nav-group.system {
		border-top: 1px solid var(--border);
		margin: 21px 0 9px;
		padding: 22px 11px 0;
	}
	.rail-nav a {
		position: relative;
		display: flex;
		gap: 11px;
		align-items: center;
		padding: 10px 12px;
		border-radius: 6px;
		margin: 2px 0;
		text-decoration: none;
		font-size: 13px;
		font-weight: 500;
		color: var(--muted-foreground);
	}
	.rail-nav a:hover {
		color: var(--foreground);
		background: var(--muted);
	}
	.rail-nav a.active {
		color: var(--nav-active-text);
		background: var(--nav-active-bg);
	}
	.rail-nav a.active::before {
		content: '';
		position: absolute;
		left: 0;
		height: 16px;
		width: 2px;
		border-radius: 2px;
		background: var(--primary);
	}
	.service {
		margin: auto 14px 18px;
		border-top: 1px solid var(--border);
		display: flex;
		align-items: center;
		gap: 10px;
		padding: 17px 4px 0;
	}
	.service-icon {
		display: grid;
		place-items: center;
		width: 33px;
		height: 33px;
		border: 1px solid var(--border);
		background: var(--card);
		border-radius: 7px;
		color: var(--muted-foreground);
	}
	.service strong {
		font-size: 12px;
		font-weight: 560;
	}
	.service small {
		font-size: 10px;
		color: var(--muted-foreground);
		margin-top: 3px;
		display: flex;
		align-items: center;
		gap: 6px;
	}
	.service i {
		height: 6px;
		width: 6px;
		border-radius: 50%;
		background: var(--muted-foreground);
	}
	.service i.good {
		background: var(--green);
	}
	.service i.bad {
		background: var(--red);
	}
	.workspace {
		min-width: 0;
	}
	.topbar {
		height: 55px;
		border-bottom: 1px solid var(--border);
		display: flex;
		align-items: center;
		justify-content: space-between;
		padding: 0 clamp(16px, 2.7vw, 46px);
		gap: 10px;
	}
	.crumb,
	.tools,
	.readonly {
		display: flex;
		align-items: center;
	}
	.crumb {
		font-size: 11.5px;
		gap: 9px;
		color: var(--muted-foreground);
		min-width: 0;
	}
	.crumb b {
		font-weight: 550;
		color: var(--foreground);
	}
	.task-crumb {
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		max-width: 22vw;
	}
	.tools {
		gap: 12px;
		color: var(--muted-foreground);
	}
	.readonly {
		white-space: nowrap;
		font-size: 11px;
		gap: 5px;
	}
	.divider {
		width: 1px;
		height: 15px;
		background: var(--border);
	}
	main {
		width: 100%;
		max-width: 1660px;
		margin: 0 auto;
		padding: 31px clamp(16px, 2.7vw, 46px) 44px;
	}
	.skip {
		position: fixed;
		left: 8px;
		top: -80px;
		z-index: 10;
		padding: 8px;
		background: var(--card);
		color: var(--foreground);
	}
	.skip:focus {
		top: 8px;
	}
	@media (max-width: 850px) and (min-width: 701px) {
		.console {
			grid-template-columns: 174px minmax(0, 1fr);
		}
		.brand {
			margin-left: 16px;
		}
	}
	@media (max-width: 700px) {
		.console {
			display: block;
		}
		.rail {
			position: static;
			height: auto;
			display: block;
			border: 0;
			border-bottom: 1px solid var(--border);
		}
		.brand {
			margin: 0;
			padding: 13px 15px;
			gap: 9px;
		}
		.brand img {
			width: 26px;
			height: 26px;
		}
		.brand strong {
			font-size: 18px;
		}
		.brand small {
			display: none;
		}
		.rail-nav {
			display: flex;
			padding: 0 8px 7px;
			overflow-x: auto;
			gap: 1px;
		}
		.rail-nav a {
			padding: 7px 8px;
			gap: 5px;
			white-space: nowrap;
			font-size: 12px;
		}
		.rail-nav a :global(svg) {
			width: 14px;
		}
		.rail-nav a.active::before,
		.nav-group,
		.service {
			display: none;
		}
		.topbar {
			height: 39px;
			padding: 0 15px;
		}
		.tools {
			gap: 6px;
		}
		main {
			padding-top: 22px;
		}
	}
	@media (max-width: 400px) {
		.rail-nav a {
			font-size: 11px;
			padding: 7px 5px;
		}
	}
</style>
