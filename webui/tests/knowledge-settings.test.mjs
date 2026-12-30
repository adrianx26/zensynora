import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

const server = await createServer({
  server: { middlewareMode: true }, appType: 'custom', optimizeDeps: { noDiscovery: true },
});
after(() => server.close());

const { default: KnowledgeView } = await server.ssrLoadModule('/src/components/KnowledgeView.tsx');
const { default: KnowledgeSettings } = await server.ssrLoadModule('/src/components/KnowledgeSettings.tsx');

test('KnowledgeView includes Settings tab with gear and wrench icon', () => {
  const html = renderToStaticMarkup(React.createElement(KnowledgeView));
  assert.match(html, /role="tab"[^>]*>.*<svg[^>]*>.*<\/svg>.*Settings<\/button>/);
});

test('KnowledgeSettings renders loading state without crashing', () => {
  const html = renderToStaticMarkup(React.createElement(KnowledgeSettings, { base: 'default' }));
  assert.match(html, /Loading settings/);
});
