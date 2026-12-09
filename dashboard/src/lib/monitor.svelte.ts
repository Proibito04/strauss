/** A route-scoped GET subscription. Only the current request can publish its result. */
export function monitor<T>(source: () => string | null, interval = 5000) {
	let data = $state.raw<T | null>(null);
	let error = $state<string | null>(null);
	let loading = $state(true);
	let revision = $state(0);
	let previous: string | null = null;

	$effect(() => {
		const url = source();
		void revision;
		if (url !== previous) {
			data = null;
			error = null;
			previous = url;
		}
		if (!url) {
			loading = false;
			return;
		}

		const controller = new AbortController();
		let timer: ReturnType<typeof setTimeout>;
		let pending = false;
		async function read(target: string) {
			clearTimeout(timer);
			if (pending || document.hidden) return;
			pending = true;
			loading = true;
			try {
				const response = await fetch(target, { signal: controller.signal, cache: 'no-store' });
				if (!response.ok) {
					const detail = (await response.json().catch(() => null))?.detail;
					throw new Error(
						typeof detail === 'string' ? detail : `Request failed (HTTP ${response.status})`
					);
				}
				const next: T = await response.json();
				if (!controller.signal.aborted) {
					data = next;
					error = null;
				}
			} catch (cause) {
				if (!controller.signal.aborted) {
					error = cause instanceof Error ? cause.message : 'Local API unavailable';
				}
			} finally {
				pending = false;
				if (!controller.signal.aborted) {
					loading = false;
					if (interval > 0) timer = setTimeout(() => void read(target), interval);
				}
			}
		}

		const visible = () => {
			if (document.hidden) return;
			if (interval === 0) document.removeEventListener('visibilitychange', visible);
			void read(url);
		};
		if (interval > 0 || document.hidden) document.addEventListener('visibilitychange', visible);
		void read(url);
		return () => {
			controller.abort();
			clearTimeout(timer);
			document.removeEventListener('visibilitychange', visible);
		};
	});

	return {
		get data() {
			return data;
		},
		get error() {
			return error;
		},
		get loading() {
			return loading;
		},
		refresh() {
			revision++;
		}
	};
}
