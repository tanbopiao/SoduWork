export default [
  {
    ignores: [
      '**/node_modules/**',
      'client/.runtime/**',
      'client/dist/**',
      'client/runner/**',
      'client/vendor/**',
      'hub-frontend/dist/**',
    ],
  },
  {
    files: ['client/**/*.{cjs,js,jsx,mjs}', 'hub-frontend/**/*.{cjs,js,jsx,mjs}'],
    languageOptions: {
      parserOptions: { ecmaFeatures: { jsx: true } },
    },
    rules: {
      'no-dupe-args': 'error',
      'no-dupe-keys': 'error',
      'no-duplicate-case': 'error',
      'no-func-assign': 'error',
      'no-import-assign': 'error',
      'no-invalid-regexp': 'error',
      'no-unsafe-finally': 'error',
      'no-unsafe-optional-chaining': 'error',
      'use-isnan': 'error',
      'valid-typeof': 'error',
    },
  },
  {
    files: ['client/main.js'],
    languageOptions: { sourceType: 'commonjs' },
  },
];
