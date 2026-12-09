import { expect, test } from '@playwright/test';

test('monitor a delegated task through its session, logs, Git changes and reported usage', async ({
	page
}) => {
	await page.goto('/');
	await expect(page.getByRole('heading', { name: 'Overview', exact: true })).toBeVisible();
	await expect(page.getByText('Connected', { exact: true })).toBeVisible();
	await page.getByRole('button', { name: '14d' }).click();
	await expect(page.getByRole('button', { name: '14d' })).toHaveAttribute('aria-pressed', 'true');

	await page
		.getByRole('navigation', { name: 'Main navigation' })
		.getByRole('link', { name: 'Tasks' })
		.click();
	await page.getByRole('searchbox').fill('missing title');
	await expect(page.getByText('No matching tasks')).toBeVisible();
	await page.getByRole('searchbox').fill('parser');
	await page.getByLabel('Filter by status').selectOption('awaiting_review');
	await page.getByRole('link', { name: 'Handle empty parser input' }).click();
	await expect(page.getByText('35526aba-eb40-4758-8ee8-dbec581ac9d3')).toBeVisible();
	const tabs = page.getByRole('navigation', { name: 'Task detail sections' });
	await tabs.getByRole('link', { name: 'Logs' }).click();
	await expect(page.getByText('Verified the empty input case.')).toBeVisible();
	await tabs.getByRole('link', { name: 'Diff' }).click();
	await expect(page.getByLabel('Git diff')).toContainText('+empty input handled');
	await expect(page.getByText('regression.txt', { exact: true })).toBeVisible();
	await page.reload();
	await expect(page.getByLabel('Git diff')).toContainText('regression.txt');
	await tabs.getByRole('link', { name: 'Usage' }).click();
	await expect(page.getByRole('heading', { name: 'Usage by call' })).toBeVisible();
	await expect(page.getByText('42', { exact: true })).toBeVisible();
	await expect(page.getByText('0', { exact: true })).toBeVisible();
});

test('open a repository, inspect aggregate usage and preserve the theme on mobile', async ({
	page
}) => {
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto('/repositories');
	await expect(page.getByRole('heading', { name: 'Repositories', exact: true })).toBeVisible();
	await expect(page.getByText('parser', { exact: true }).first()).toBeVisible();
	await page
		.getByRole('navigation', { name: 'Main navigation' })
		.getByRole('link', { name: 'Usage' })
		.click();
	await expect(page.getByRole('heading', { name: 'Usage by agent and model' })).toBeVisible();
	await expect(page.getByRole('link', { name: 'parser-101', exact: true })).toBeVisible();
	await page.getByRole('button', { name: 'Switch to light mode' }).click();
	await page.reload();
	await expect(page.getByRole('button', { name: 'Switch to dark mode' })).toBeVisible();
	await expect
		.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth))
		.toBe(true);
});

test('poll task state and recover when a read temporarily fails', async ({ page }) => {
	let reads = 0;
	await page.route('**/api/tasks?**', async (route) => {
		reads++;
		if (reads === 1)
			return route.fulfill({ status: 503, json: { detail: 'Temporary read failure' } });
		const original = await route.fetch();
		const data = await original.json();
		if (reads > 2)
			data.tasks.find((task: { task_id: string }) => task.task_id === 'parser-101').status =
				'approved';
		return route.fulfill({ json: data });
	});
	await page.goto('/tasks');
	await expect(page.getByRole('alert')).toContainText('Temporary read failure');
	await page.getByRole('button', { name: 'Retry' }).click();
	const row = page.getByRole('row').filter({ hasText: 'Handle empty parser input' });
	await expect(row).toContainText('Awaiting review');
	await expect(row).toContainText('Approved', { timeout: 12_000 });
});

test('confirm cancellation of a waiting task', async ({ page }) => {
	await page.goto('/tasks/follow-up');
	const cancel = page.getByRole('button', { name: 'Cancel task' });
	page.once('dialog', (dialog) => dialog.dismiss());
	await cancel.click();
	await expect(cancel).toBeVisible();
	page.once('dialog', (dialog) => dialog.accept());
	await cancel.click();
	await expect(page.locator('.task-actions')).toContainText('Cancelled');
	await expect(cancel).toHaveCount(0);
	await page.reload();
	await expect(page.locator('.task-actions')).toContainText('Cancelled');
});

test('inspect the integrated snapshot after worktree cleanup', async ({ page }) => {
	await page.goto('/tasks/archived-task');
	await expect(page.getByText('Worktree removed', { exact: true })).toBeVisible();
	await expect(page.getByText('reviewed-fix', { exact: true })).toBeVisible();
	await page.getByRole('link', { name: 'Diff', exact: true }).click();
	await expect(page.getByRole('heading', { name: 'Approved snapshot diff' })).toBeVisible();
	await expect(page.getByLabel('Git diff')).toContainText('+empty input handled');
});

test('count queued corrections and show why a task is waiting or stopping', async ({ page }) => {
	await page.route('**/api/overview?**', async (route) => {
		const response = await route.fetch();
		const data = await response.json();
		data.counts = { queued: 1, changes_requested: 2, awaiting_review: 4 };
		await route.fulfill({ json: data });
	});
	await page.goto('/');
	const queue = page.getByRole('link', { name: 'Queued 3', exact: true });
	await expect(queue).toBeVisible();
	const distribution = page
		.locator('section')
		.filter({ has: page.getByRole('heading', { name: 'Task distribution' }) });
	await expect(distribution.getByRole('listitem').filter({ hasText: 'In review' })).toContainText(
		'4'
	);
	await expect(distribution.getByRole('listitem').filter({ hasText: 'Queued' })).toContainText('3');
	await queue.click();
	await expect(page.getByLabel('Filter by status')).toHaveValue('waiting');
	await page.getByLabel('Filter by status').selectOption({ label: 'Correction queued' });
	await expect(page).toHaveURL(/status=changes_requested/);

	let cancelling = false;
	await page.route('**/api/tasks/parser-101', async (route) => {
		const response = await route.fetch();
		const data = await response.json();
		Object.assign(data, {
			status: cancelling ? 'running' : 'queued',
			cancellation_requested: cancelling,
			dependencies: ['setup-100'],
			blocked_by: cancelling ? {} : { 'setup-100': 'awaiting_review' }
		});
		await route.fulfill({ json: data });
	});
	await page.goto('/tasks/parser-101');
	const blocked = page.locator('dt').filter({ hasText: 'Waiting on' }).locator('+ dd');
	await expect(blocked.getByRole('link', { name: 'setup-100' })).toHaveAttribute(
		'href',
		'/tasks/setup-100'
	);
	await expect(blocked).toContainText('Awaiting review');
	cancelling = true;
	await page.reload();
	await expect(page.locator('dt').filter({ hasText: 'Cancellation' }).locator('+ dd')).toHaveText(
		'Requested'
	);
	await expect(blocked).toHaveCount(0);
});
