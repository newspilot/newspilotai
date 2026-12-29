import type {
	IDataObject,
	IExecuteFunctions,
	IHttpRequestMethods,
	IPollFunctions,
} from 'n8n-workflow';

export type Context = IExecuteFunctions | IPollFunctions;

/** Calls the site's read-only articles API (/api/v1) with the credential's key. */
export async function apiRequest(
	this: Context,
	path: string,
	qs: IDataObject = {},
): Promise<IDataObject> {
	const credentials = await this.getCredentials('newsPilotApi');
	const base = String(credentials.url).trim().replace(/\/+$/, '');
	return (await this.helpers.httpRequestWithAuthentication.call(this, 'newsPilotApi', {
		method: 'GET' as IHttpRequestMethods,
		url: `${base}/api/v1${path}`,
		qs,
		json: true,
	})) as IDataObject;
}
