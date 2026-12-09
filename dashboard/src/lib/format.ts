const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const time = new Intl.DateTimeFormat(undefined, {
	month: 'short',
	day: 'numeric',
	hour: '2-digit',
	minute: '2-digit'
});

export function formatCount(value: number | null | undefined) {
	return value == null ? '—' : number.format(value);
}
export function formatTime(value: string | null | undefined) {
	if (!value) return '—';
	const date = new Date(value);
	return Number.isNaN(date.valueOf()) ? '—' : time.format(date);
}
export function formatDuration(seconds: number | null | undefined) {
	if (seconds == null) return '—';
	if (seconds < 60) return `${number.format(seconds)}s`;
	const minutes = Math.floor(seconds / 60);
	return minutes < 60
		? `${minutes}m ${Math.floor(seconds % 60)}s`
		: `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}
export function repoName(path: string) {
	return path.split('/').filter(Boolean).at(-1) || path;
}
export function statusLabel(status: string) {
	if (status === 'changes_requested') return 'Correction queued';
	const label = status.replaceAll('_', ' ');
	return label.charAt(0).toUpperCase() + label.slice(1);
}
