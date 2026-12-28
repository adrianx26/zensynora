import assert from 'node:assert/strict';
import { after, test } from 'node:test';
import React, { act } from 'react';
import TestRenderer from 'react-test-renderer';
import { createServer } from 'vite';

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const windowMock = new EventTarget();
Object.assign(windowMock, { location: new URL('https://example.test/'), setTimeout, clearTimeout });
globalThis.window = windowMock;

const server = await createServer({ server: { middlewareMode: true }, appType: 'custom', optimizeDeps: { noDiscovery: true } });
after(() => server.close());

const {
  clampIframeHeight,
  extractIframeMessageHeight,
} = await server.ssrLoadModule('/src/iframeResize.ts');
const { default: ResizableIframe } = await server.ssrLoadModule('/src/components/ResizableIframe.tsx');

test('clampIframeHeight bounds values to min/max and rejects invalid numbers', () => {
  assert.equal(clampIframeHeight(50, 180, 1600), 180);
  assert.equal(clampIframeHeight(5000, 180, 1600), 1600);
  assert.equal(clampIframeHeight(412.6, 180, 1600), 413);
  assert.equal(clampIframeHeight(Number.NaN, 180, 1600), 180);
  assert.equal(clampIframeHeight(-20, 180, 1600), 180);
});

test('extractIframeMessageHeight parses resize postMessage payloads safely', () => {
  assert.equal(extractIframeMessageHeight({ type: 'resize', height: 520 }), 520);
  assert.equal(extractIframeMessageHeight({ type: 'iframe-resize', scrollHeight: 740 }), 740);
  assert.equal(extractIframeMessageHeight({ type: 'other', height: 500 }), null);
  assert.equal(extractIframeMessageHeight({ type: 'resize', height: -10 }), null);
  assert.equal(extractIframeMessageHeight('not-an-object'), null);
});

test('ResizableIframe supports keyboard manual resize and Auto reset', async () => {
  let tree;
  await act(async () => {
    tree = TestRenderer.create(React.createElement(ResizableIframe, {
      src: 'about:blank',
      initialHeight: 300,
      minHeight: 180,
      maxHeight: 900,
    }));
  });

  const iframe = tree.root.findByType('iframe');
  assert.equal(iframe.props.style.height, '300px');

  const handle = tree.root.findByProps({ className: 'resizable-iframe-handle' });
  await act(async () => {
    handle.props.onKeyDown({ key: 'ArrowDown', preventDefault() {} });
  });
  assert.equal(tree.root.findByType('iframe').props.style.height, '324px');

  const autoBtn = tree.root.findAllByType('button').find(b => b.children.includes('Auto'));
  assert.ok(autoBtn, 'Auto reset button should appear after manual resize');
  await act(async () => {
    autoBtn.props.onClick();
  });
  assert.equal(tree.root.findByType('iframe').props.style.height, '300px');
});
