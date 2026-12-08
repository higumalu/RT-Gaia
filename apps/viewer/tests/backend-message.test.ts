import { describe, expect, it } from 'vitest';
import { backendMessage } from '../src/core/transport/errors';

describe('backendMessage', () => {
  it('shows the problems of a backend rejection, not the path and JSON', () => {
    const e = new Error('HTTP 422 /studies/1.2.3/planning/jobs: {"detail":{"code":"NO_CT","message":"No CT","problems":["The case has no CT"]}}');
    expect(backendMessage(e)).toBe('The case has no CT');
  });
  it('falls back to the message, then the plain text', () => {
    expect(backendMessage(new Error('HTTP 409 /x: {"detail":{"code":"BUSY","message":"Busy"}}'))).toBe('Busy');
    expect(backendMessage(new Error('HTTP 400 /x: {"detail":"Bad request"}'))).toBe('Bad request');
    expect(backendMessage(new Error('network down'))).toBe('network down');
    expect(backendMessage('HTTP 500 /x: not json {oops')).toBe('HTTP 500 /x: not json {oops');
  });
});
