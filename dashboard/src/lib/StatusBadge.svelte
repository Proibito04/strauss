<script lang="ts">
	import { Badge } from '#lib/components/ui/badge/index.js';
	import { statusLabel } from '#lib/format.js';
	let { status }: { status: string } = $props();
</script>

<Badge variant="outline" class="task-status" data-status={status}>
	<span class="status-dot"></span>{statusLabel(status)}
</Badge>
