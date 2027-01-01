import { pattern } from '@stoplight/spectral-functions';
import { oas } from '@stoplight/spectral-rulesets';

export default {
  extends: [oas],
  rules: {
    'path-params': 'off',
    'oas3-valid-media-example': {
      ...oas.rules['oas3-valid-media-example'],
      // Inspect OpenAPI objects at their defined locations. A referenced payload can
      // itself have properties named schema and examples.
      given: [
        '$.paths[*].parameters[*]',
        '$.paths[*].parameters[*].content[*]',
        '$.paths[*][*].parameters[*]',
        '$.paths[*][*].parameters[*].content[*]',
        '$.paths[*][*].requestBody.content[*]',
        '$.paths[*][*].responses[*].content[*]',
        '$.paths[*][*].responses[*].headers[*]',
        '$.paths[*][*].responses[*].headers[*].content[*]',
        '$.components.parameters[*]',
        '$.components.parameters[*].content[*]',
        '$.components.headers[*]',
        '$.components.headers[*].content[*]',
        '$.components.requestBodies[*].content[*]',
        '$.components.responses[*].content[*]',
        '$.components.responses[*].headers[*]',
        '$.components.responses[*].headers[*].content[*]',
      ],
    },
    'operation-tags': 'warn',
    'oas3-api-servers': 'warn',
    'info-contact': 'warn',
    'oas3-unused-component': 'warn',
    'operation-operationId-unique': 'error',
    'oas3-valid-schema-example': 'error',
    'no-script-tags-in-markdown': 'warn',
    'operation-description': 'info',
    'info-description': 'info',
    'sample-resource-example-naming': {
      description: 'Sample resource example values should use the example- prefix',
      message: "{{value}} uses a non-standard placeholder prefix; use 'example-' for sample resource names",
      severity: 'warn',
      given: ['$..example', '$..examples[*]'],
      // biome-ignore lint/suspicious/noThenProperty: Spectral rules define a 'then' property
      then: {
        function: pattern,
        functionOptions: { notMatch: '^(my|test|foo|demo|sample)-[a-z]' },
      },
    },
  },
};
