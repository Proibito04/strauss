<script lang="ts">
	import { ChevronLeft, ChevronRight } from '@lucide/svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	let {
		offset,
		next,
		limit,
		change
	}: { offset: number; next: number | null; limit: number; change: (offset: number) => void } =
		$props();
</script>

{#if offset > 0 || next !== null}
	<div class="mon-page-controls">
		<Button
			variant="outline"
			size="xs"
			disabled={offset === 0}
			onclick={() => change(Math.max(0, offset - limit))}
		>
			<ChevronLeft size={12} />Previous
		</Button>
		<span>Page {Math.floor(offset / limit) + 1}</span>
		<Button
			variant="outline"
			size="xs"
			disabled={next === null}
			onclick={() => next !== null && change(next)}
		>
			Next <ChevronRight size={12} />
		</Button>
	</div>
{/if}
