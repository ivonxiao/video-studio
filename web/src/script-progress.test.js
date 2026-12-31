import test from 'node:test';
import assert from 'node:assert/strict';
import {progressFor,videoStatus} from './script-progress.js';

test('count completed shots independently of assets and assembly',()=>{
  const shots=Array.from({length:31},(_,i)=>({number:i+1,frames:i<9?96:null,references:[1]}));
  const run={phase:'render',render_scope:{episode:1},episodes:[{position:1,shots}],assets:[{id:1,ready:true}]};
  assert.deepEqual(progressFor(run),[9,31,'个镜头已完成']);
  run.render_scope.shot=10;
  assert.deepEqual(progressFor(run),[0,1,'个镜头已完成']);
});

test('unreachable and stale video status can recover',()=>{
  const run={phase:'render',active_shot:{episode:1,shot:10},video_poll:{stage:'retry',checked_at:new Date(0).toISOString(),error:'HTTP 502',failures:2}};
  assert.match(videoStatus(run,500).warning,/HTTP 502/);
  Object.assign(run.video_poll,{stage:'running',error:null});
  assert.equal(videoStatus(run,500).warning,null);
  assert.match(videoStatus(run,50000).warning,/45 秒/);
});

test('an old playable version does not count as a completed retake',()=>{
  const shot={number:1,frames:120,retaking:true};
  const run={phase:'render',render_scope:{episode:1,shot:1},episodes:[{position:1,shots:[shot]}]};
  assert.equal(progressFor(run)[0],0);
  delete shot.retaking;
  assert.equal(progressFor(run)[0],1);
});
