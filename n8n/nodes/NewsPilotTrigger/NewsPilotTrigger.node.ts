import {
	NodeApiError,
	NodeConnectionTypes,
	type IDataObject,
	type INodeExecutionData,
	type INodeType,
	type INodeTypeDescription,
	type IPollFunctions,
	type JsonObject,
} from 'n8n-workflow';

import { apiRequest } from '../shared';

type Change = { cursor: string; type: string; id: string; at: string; article: IDataObject | null };

const MAX_PAGES = 20; // up to 1,000 changes per poll; the rest come on the next poll

export class NewsPilotTrigger implements INodeType {
	description: INodeTypeDescription = {
		displayName: 'NewsPilot AI Trigger',
		name: 'newsPilotTrigger',
		icon: { light: 'file:newspilot.svg', dark: 'file:newspilot.dark.svg' },
		group: ['trigger'],
		version: 1,
		subtitle: '={{"On " + $parameter["events"].join(", ")}}',
		description:
			'Starts the workflow when a self-hosted NewsPilot AI site publishes, updates or takes down an article',
		defaults: { name: 'NewsPilot AI Trigger' },
		polling: true,
		inputs: [],
		outputs: [NodeConnectionTypes.Main],
		credentials: [{ name: 'newsPilotApi', required: true }],
		properties: [
			{
				displayName: 'Events',
				name: 'events',
				type: 'multiOptions',
				required: true,
				options: [
					{
						name: 'Article Published',
						value: 'article.published',
						description:
							'An article went live for the first time (or again, after being taken down)',
					},
					{
						name: 'Article Taken Down',
						value: 'article.unpublished',
						description: 'An article was taken down. The item has its ID but no article.',
					},
					{
						name: 'Article Updated',
						value: 'article.updated',
						description:
							'Readers would see something new: an approved new version, section, byline or image',
					},
				],
				default: ['article.published'],
			},
		],
	};

	async poll(this: IPollFunctions): Promise<INodeExecutionData[][] | null> {
		const events = this.getNodeParameter('events', []) as string[];
		const state = this.getWorkflowStaticData('node');
		const manual = this.getMode() === 'manual';

		try {
			// The first time it is switched on, start from now: older changes aren't sent as if they were new.
			// A manual test run always shows the most recent change of the chosen kinds, so there is data to map.
			if (manual || state.cursor === undefined) {
				const { cursor, latest } = await readAll.call(this, '0', events);
				if (!manual) {
					state.cursor = cursor;
					return null;
				}
				return latest ? [[{ json: flatten(latest) }]] : null;
			}

			let cursor = String(state.cursor);
			const found: Change[] = [];
			for (let page = 0; page < MAX_PAGES; page++) {
				const answer = await apiRequest.call(this, '/changes', { after: cursor, limit: 50 });
				found.push(...((answer.changes as Change[]) ?? []));
				cursor = String(answer.next ?? cursor);
				if (!answer.more) break;
			}
			state.cursor = cursor;
			const wanted = found.filter((c) => events.includes(c.type));
			return wanted.length ? [wanted.map((c) => ({ json: flatten(c) }))] : null;
		} catch (error) {
			throw new NodeApiError(this.getNode(), error as JsonObject);
		}
	}
}

/** Reads the whole feed from a cursor: where it ends, and the last change of the chosen kinds. */
async function readAll(
	this: IPollFunctions,
	from: string,
	events: string[],
): Promise<{ cursor: string; latest: Change | undefined }> {
	let cursor = from;
	let latest: Change | undefined;
	for (;;) {
		const answer = await apiRequest.call(this, '/changes', { after: cursor, limit: 50 });
		for (const change of (answer.changes as Change[]) ?? []) {
			if (events.includes(change.type)) latest = change;
		}
		cursor = String(answer.next ?? cursor);
		if (!answer.more) return { cursor, latest };
	}
}

/** One item per change: the article's fields at the top level, with what happened and when. */
function flatten(change: Change): IDataObject {
	return {
		...(change.article ?? { id: change.id }),
		event: change.type,
		eventAt: change.at,
		cursor: change.cursor,
	};
}
