import { defineEnvVars } from '@sveltejs/kit/env';

export const variables = defineEnvVars({
	DATABASE_URL: { description: 'Optional starter Drizzle connection.', schema: (value) => value }
});
