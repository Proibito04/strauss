<script lang="ts">
	import { Button } from '#lib/components/ui/button/index.js';
	import type { Task } from './types.js';

	let { task, refresh }: { task: Task; refresh: () => void } = $props();
	let sending = $state(false);
	let message = $state('');

	async function cancel() {
		if (!window.confirm(`Cancel “${task.title}” and its queued dependants?`)) return;
		sending = true;
		message = '';
		try {
			const response = await fetch('/api/tasks/' + encodeURIComponent(task.task_id) + '/cancel', {
				method: 'POST',
				headers: { 'If-Match': '"' + task.updated_at + '"' }
			});
			if (!response.ok) {
				const body = await response.json().catch(() => null);
				throw new Error(body?.detail ?? `Cancellation failed (HTTP ${response.status})`);
			}
			message = 'Cancellation requested.';
		} catch (error) {
			message = error instanceof Error ? error.message : 'The local API is unavailable.';
		} finally {
			sending = false;
			refresh();
		}
	}
</script>

<Button variant="outline" size="sm" disabled={sending} onclick={cancel}>Cancel task</Button>
{#if message}<span class="task-footnote" role="status">{message}</span>{/if}
