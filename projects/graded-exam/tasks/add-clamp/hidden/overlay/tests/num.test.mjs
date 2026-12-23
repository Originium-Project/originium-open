import { test } from 'node:test';
import assert from 'node:assert/strict';
import { double, isEven, clamp } from '../src/num.mjs';

test('double doubles', () => {
  assert.equal(double(4), 8);
});

test('isEven detects parity', () => {
  assert.equal(isEven(4), true);
  assert.equal(isEven(7), false);
});

test('clamp raises values below min', () => {
  assert.equal(clamp(-5, 0, 10), 0);
});

test('clamp lowers values above max', () => {
  assert.equal(clamp(50, 0, 10), 10);
});

test('clamp rejects min greater than max', () => {
  assert.throws(() => clamp(1, 10, 0), RangeError);
});
