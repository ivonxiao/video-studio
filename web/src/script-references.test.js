import test from 'node:test';
import assert from 'node:assert/strict';
import {assetMarker,compilePrompt,namedPrompt,speakerBindings} from './script-references.js';

const assets = [
  {id:1,name:'王诚',kind:'character'}, {id:2,name:'王诚 / 外套',kind:'outfit',parent:1},
  {id:3,name:'马忠',kind:'character'}, {id:4,name:'公交站',kind:'location'},
];
test('reference labels and uploaded order stay together when editing or switching models',()=>{
  const template = '<Picture 1> and <Picture 2>, again <Picture 1>';
  const text = namedPrompt(template,'<Picture {}>',[assets[1],assets[3]]);
  assert.deepEqual(compilePrompt(text,'<Picture {}>',assets,[2,4]),{references:[2,4],prompt:template,error:''});
  const revised = text.replaceAll(assetMarker(assets[1]),assetMarker(assets[2]));
  assert.deepEqual(compilePrompt(revised,'@图片{}',assets,[2,4]),{references:[4,3],prompt:'@图片2 and @图片1, again @图片2',error:''});
  assert.ok(compilePrompt('@【未知】','图{}',assets,[]).error);
});
test('voice-only speaker has no image slot, visible actors resolve to their actual looks',()=>{
  assert.deepEqual(speakerBindings('王诚',[assets[3]],assets),[]);
  assert.deepEqual(speakerBindings('王诚、马忠',[assets[1],assets[3],assets[2]],assets),[0,2]);
});
