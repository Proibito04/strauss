<script lang="ts">
	let { text }: { text: string } = $props();
	const lines = $derived(text.split('\n'));
	function tone(line: string) {
		if (/\b(error|fail(?:ed|ure)?|exception|traceback)\b/i.test(line)) return 'line-error';
		if (/\b(warn(?:ing)?|timed out)\b/i.test(line)) return 'line-warning';
		if (/\b(ok|pass(?:ed)?|success(?:ful)?)\b/i.test(line)) return 'line-pass';
		return '';
	}
</script>

<pre class="task-output"><code
		>{#each lines as line, index (index)}<span class={tone(line)}
				>{line}{index < lines.length - 1 ? '\n' : ''}</span
			>{/each}</code
	></pre>
