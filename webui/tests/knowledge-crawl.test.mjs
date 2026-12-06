import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

const server = await createServer({
  server: { middlewareMode: true }, appType: 'custom', optimizeDeps: { noDiscovery: true },
});
after(() => server.close());
const { default: KnowledgeImport } = await server.ssrLoadModule('/src/components/KnowledgeImport.tsx');
const { default: KnowledgeJobs } = await server.ssrLoadModule('/src/components/KnowledgeJobs.tsx');

test('assimilation exposes depth choices and the extension entry point', () => {
  const html = renderToStaticMarkup(React.createElement(KnowledgeImport, {
    base: 'test', open: true, initialTab: 'assimilate', onClose: () => {}, onDone: () => {},
  }));
  assert.match(html, /URL crawl depth/);
  assert.match(html, /<option value="0">0 — source page only; do not follow links<\/option>/);
  assert.match(html, /<option value="1" selected="">/);
  assert.match(html, /<option value="3">3 — follow links through level 3 \(maximum\)<\/option>/);
  assert.match(html, /Extend Assimilation/);
  assert.match(html, /does not resume a saved frontier/);
  assert.match(html, /separate research may read other pages/);
});

const job = {
  id: '1', kind: 'assimilation', source: 'source', base: 'test', status: 'done',
  progress: '', error: '', elapsed: 1, result: null,
};
const renderJobs = jobs => renderToStaticMarkup(React.createElement(KnowledgeJobs, {
  base: 'test', jobs, setJobs: () => {}, onDone: () => {},
}));

test('job progress and finished results distinguish attempted from selected depth', () => {
  const html = renderJobs([
    { ...job, id: 'running', status: 'running', progress: 'crawling level 2 (1/3 pages): https://example.com' },
    { ...job, result: { created: 1, updated: 0, crawl_depth: 3, crawl_levels: [
      { level: 0, count: 1, items: [{ status: 'processed' }] },
      { level: 1, count: 1, items: [{ status: 'miss_info' }] },
      { level: 2, count: 0, items: [] },
    ] } },
  ]);
  assert.match(html, /crawling level 2/);
  assert.match(html, /crawl depth selected 3, highest level attempted 1/);
  assert.match(html, /pages per level: L0 1 found \(1 attempted\), L1 1 found \(1 attempted\), L2 0 found \(0 attempted\), L3 not reached/);
});

test('batch crawl results identify each source without inventing a depth for topics', () => {
  const html = renderJobs([{ ...job, result: { batch: true, created: 1, updated: 0, runs: [
    { request: 'https://example.com', success: true, crawl_depth: 2, crawl_levels: [
      { level: 0, count: 1, items: [{}] }, { level: 1, count: 1, items: [{}] },
    ] },
    { request: 'topic', success: true, crawl_depth: 0, crawl_levels: [] },
  ] } }]);
  assert.match(html, /https:\/\/example.com: crawl depth selected 2, highest level attempted 1/);
  assert.doesNotMatch(html, /topic: crawl depth/);
});
