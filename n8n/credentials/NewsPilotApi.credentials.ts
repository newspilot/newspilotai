import type {
	IAuthenticateGeneric,
	Icon,
	ICredentialTestRequest,
	ICredentialType,
	INodeProperties,
} from 'n8n-workflow';

export class NewsPilotApi implements ICredentialType {
	name = 'newsPilotApi';

	displayName = 'NewsPilot AI API';

	icon: Icon = {
		light: 'file:../nodes/NewsPilot/newspilot.svg',
		dark: 'file:../nodes/NewsPilot/newspilot.dark.svg',
	};

	documentationUrl = 'https://github.com/newspilot/newspilotai/blob/main/n8n/README.md#credentials';

	properties: INodeProperties[] = [
		{
			displayName: 'Site Address',
			name: 'url',
			type: 'string',
			default: '',
			required: true,
			placeholder: 'https://news.example.com',
			description:
				"Your NewsPilot AI site's address: the domain set in its admin panel under Connections",
		},
		{
			displayName: 'API Key',
			name: 'apiKey',
			type: 'string',
			typeOptions: { password: true },
			default: '',
			required: true,
			description: 'A key made in the admin panel under Setup → API. It starts with npk_.',
		},
	];

	authenticate: IAuthenticateGeneric = {
		type: 'generic',
		properties: {
			headers: {
				Authorization: '=Bearer {{$credentials.apiKey}}',
			},
		},
	};

	test: ICredentialTestRequest = {
		request: {
			baseURL: '={{$credentials.url.replace(/\\/+$/, "")}}/api/v1',
			url: '/site',
		},
	};
}
