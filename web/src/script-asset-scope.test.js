import test from 'node:test';
import assert from 'node:assert/strict';
import {assetScope, firstTrial} from './script-asset-scope.js';

function project() {
  return {
    assets:[{id:1,ready:true},{id:2,ready:true,approved:true,parent:1},{id:3}],
    episodes:[
      {position:1,shots:[{number:1,references:[3],editable:true},{number:2,references:[2],editable:true}]},
      {position:2,shots:[{number:1,references:[1],editable:true}]},
    ],
  };
}

test('trial needs approved base and look, unrelated assets only block their scopes',()=>{
  const run = project();
  const trial = ()=>firstTrial(run.episodes,assetScope(run),{limit:1});
  assert.equal(trial(),null);
  run.assets[0].approved = true;
  assert.deepEqual(trial(),{episode:1,shot:2});
  assert.equal(assetScope(run,trial()).cleared,true);
  assert.equal(assetScope(run,{episode:1}).cleared,false);
  assert.equal(assetScope(run,{episode:2}).cleared,true);
  assert.equal(assetScope(run).cleared,false);
  run.episodes[0].shots[0].frames = 96;
  assert.equal(assetScope(run).cleared,true);
  run.assets[0].ready = false;
  assert.equal(trial(),null);
});

test('unbound shots need explicit confirmation and a compatible model',()=>{
  const shot = {number:1,references:[],editable:true};
  const run = {assets:[],episodes:[{position:1,shots:[shot]}]};
  assert.equal(assetScope(run).cleared,false);
  shot.no_reference_confirmed = true;
  const review = assetScope(run);
  assert.equal(review.cleared,true);
  assert.equal(firstTrial(run.episodes,review,{requiresReference:true}),null);
  assert.deepEqual(firstTrial(run.episodes,review,{requiresReference:false}),{episode:1,shot:1});
});

test('resume can poll submitted shots, but cannot bypass review for a new submission',()=>{
  const run = project();
  const scope = {episode:1,resume:true};
  run.episodes[0].shots[0].submitted = true;
  assert.equal(assetScope(run,scope).cleared,false);
  run.episodes[0].shots[1].submitted = true;
  assert.equal(assetScope(run,scope).cleared,true);
  assert.equal(assetScope(run,{episode:1}).cleared,false);
});

test('fill and rewrite count only the affected segments and their approved assets',()=>{
  const run = project();
  const [pending,completed] = run.episodes[0].shots;
  Object.assign(completed,{frames:96,submitted:true,regenerable:true});
  run.assets[0].approved=true;
  const scope={episode:1,prompts:true};
  assert.deepEqual(assetScope(run,scope).shots,[pending]);
  const rewrite=assetScope(run,{...scope,regenerate:true});
  assert.deepEqual(rewrite.shots,[completed]);
  assert.equal(rewrite.cleared,true);
  run.assets[1].approved=false;
  assert.equal(assetScope(run,{...scope,regenerate:true}).cleared,false);
});

test('a retake reviews the selected segment even though it has a playable version',()=>{
  const run=project();
  const shot=run.episodes[0].shots[1];
  Object.assign(shot,{frames:120,submitted:true});
  const scope={episode:1,shot:2,retake:true};
  assert.deepEqual(assetScope(run,scope).shots,[shot]);
  assert.equal(assetScope(run,scope).cleared,false);
  run.assets[0].approved=true;
  assert.equal(assetScope(run,scope).cleared,true);
});
