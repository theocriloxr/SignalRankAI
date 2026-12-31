const assert = require('node:assert/strict');
const test = require('node:test');
const xcode = require('xcode');

test('xcode generates unique project references with its installed UUID dependency', () => {
  const project = xcode.project('dependency-contract.pbxproj');
  project.hash = { project: { objects: { PBXGroup: {} } } };
  const references = project.hash.project.objects.PBXGroup;
  for (let index = 0; index < 256; index += 1) {
    const id = project.generateUuid();
    assert.match(id, /^[A-F0-9]{24}$/);
    assert.equal(Object.hasOwn(references, id), false);
    references[id] = { isa: 'PBXGroup', children: [], sourceTree: '"<group>"' };
  }
  assert.equal(project.allUuids().length, 256);
  const serialized = project.writeSync();
  for (const id of Object.keys(references)) assert.ok(serialized.includes(id));
});

test('xcode generates references without the vulnerable uuid package', () => {
  // xcode 4 uses its own generator; the former uuid override and its range tests are retired.
  const { dependencies = {} } = require('xcode/package.json');
  assert.equal(Object.hasOwn(dependencies, 'uuid'), false);
});
