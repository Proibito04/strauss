<script lang="ts">
	import { ChevronLeft, ChevronRight } from '@lucide/svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	let {
		label,
		previous,
		next
	}: {
		label: string;
		previous?: (() => void) | null;
		next?: (() => void) | null;
	} = $props();
</script>

<div class="task-pager">
	<span>{label}</span>
	<div>
		<Button variant="outline" size="xs" disabled={!previous} onclick={() => previous?.()}>
			<ChevronLeft size={14} />Previous
		</Button>
		<Button variant="outline" size="xs" disabled={!next} onclick={() => next?.()}>
			Next<ChevronRight size={14} />
		</Button>
	</div>
</div>
