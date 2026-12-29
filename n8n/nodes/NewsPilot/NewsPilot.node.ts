import {
	NodeApiError,
	NodeConnectionTypes,
	NodeOperationError,
	type IDataObject,
	type IExecuteFunctions,
	type INodeExecutionData,
	type INodeType,
	type INodeTypeDescription,
	type JsonObject,
} from 'n8n-workflow';

import { apiRequest } from '../shared';

// Programmatic rather than declarative: "Get Many" with Return All has to follow the API's `more` flag page by page
// and stop at the limit across pages, which is simpler and clearer as code.
export class NewsPilot implements INodeType {
	description: INodeTypeDescription = {
		displayName: 'NewsPilot AI',
		name: 'newsPilot',
		icon: { light: 'file:newspilot.svg', dark: 'file:newspilot.dark.svg' },
		group: ['input'],
		version: 1,
		subtitle: '={{$parameter["operation"] + ": " + $parameter["resource"]}}',
		description: 'Read published articles from a self-hosted NewsPilot AI site',
		defaults: { name: 'NewsPilot AI' },
		usableAsTool: true,
		inputs: [NodeConnectionTypes.Main],
		outputs: [NodeConnectionTypes.Main],
		credentials: [{ name: 'newsPilotApi', required: true }],
		properties: [
			{
				displayName: 'Resource',
				name: 'resource',
				type: 'options',
				noDataExpression: true,
				options: [
					{ name: 'Article', value: 'article' },
					{ name: 'Site', value: 'site' },
				],
				default: 'article',
			},
			{
				displayName: 'Operation',
				name: 'operation',
				type: 'options',
				noDataExpression: true,
				displayOptions: { show: { resource: ['article'] } },
				options: [
					{
						name: 'Get',
						value: 'get',
						description: 'Get a published article',
						action: 'Get an article',
					},
					{
						name: 'Get Many',
						value: 'getAll',
						description: 'Get published articles, newest first',
						action: 'Get many articles',
					},
				],
				default: 'getAll',
			},
			{
				displayName: 'Operation',
				name: 'operation',
				type: 'options',
				noDataExpression: true,
				displayOptions: { show: { resource: ['site'] } },
				options: [
					{
						name: 'Get',
						value: 'get',
						description: "Get the site's name, language, sections and authors",
						action: 'Get the site',
					},
				],
				default: 'get',
			},
			{
				displayName: 'Article ID',
				name: 'articleId',
				type: 'string',
				required: true,
				default: '',
				displayOptions: { show: { resource: ['article'], operation: ['get'] } },
				description: "The article's ID, as the trigger or Get Many gives it",
			},
			{
				displayName: 'Return All',
				name: 'returnAll',
				type: 'boolean',
				default: false,
				displayOptions: { show: { resource: ['article'], operation: ['getAll'] } },
				description: 'Whether to return all results or only up to a given limit',
			},
			{
				displayName: 'Limit',
				name: 'limit',
				type: 'number',
				typeOptions: { minValue: 1 },
				default: 50,
				displayOptions: {
					show: { resource: ['article'], operation: ['getAll'], returnAll: [false] },
				},
				description: 'Max number of results to return',
			},
		],
	};

	async execute(this: IExecuteFunctions): Promise<INodeExecutionData[][]> {
		const items = this.getInputData();
		const returnData: INodeExecutionData[] = [];

		for (let i = 0; i < items.length; i++) {
			try {
				const resource = this.getNodeParameter('resource', i) as string;
				const operation = this.getNodeParameter('operation', i) as string;
				let results: IDataObject[];

				if (resource === 'site' && operation === 'get') {
					results = [await apiRequest.call(this, '/site')];
				} else if (resource === 'article' && operation === 'get') {
					const id = (this.getNodeParameter('articleId', i) as string).trim();
					if (!id) {
						throw new NodeOperationError(this.getNode(), 'Article ID is empty', { itemIndex: i });
					}
					results = [await apiRequest.call(this, `/articles/${encodeURIComponent(id)}`)];
				} else if (resource === 'article' && operation === 'getAll') {
					const returnAll = this.getNodeParameter('returnAll', i) as boolean;
					const limit = returnAll ? Infinity : (this.getNodeParameter('limit', i) as number);
					results = [];
					for (let page = 1; results.length < limit; page++) {
						const answer = await apiRequest.call(this, '/articles', {
							page,
							limit: Math.min(50, limit - results.length),
						});
						results.push(...((answer.articles as IDataObject[]) ?? []));
						if (!answer.more) break;
					}
				} else {
					throw new NodeOperationError(
						this.getNode(),
						`The operation "${operation}" isn't supported for "${resource}"`,
						{ itemIndex: i },
					);
				}

				for (const json of results) {
					returnData.push({ json, pairedItem: { item: i } });
				}
			} catch (error) {
				if (this.continueOnFail()) {
					returnData.push({ json: { error: (error as Error).message }, pairedItem: { item: i } });
					continue;
				}
				if (error instanceof NodeOperationError) {
					throw new NodeOperationError(this.getNode(), error, { itemIndex: i });
				}
				throw new NodeApiError(this.getNode(), error as JsonObject, { itemIndex: i });
			}
		}
		return [returnData];
	}
}
