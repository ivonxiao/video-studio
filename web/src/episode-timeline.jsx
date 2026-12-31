import React, {useEffect, useRef, useState} from 'react';
import {Alert, Button, Segmented, Slider, Space, Tag} from 'antd';
import {DownloadOutlined, FullscreenExitOutlined, FullscreenOutlined, LeftOutlined, PauseOutlined, PlayCircleOutlined, RightOutlined} from '@ant-design/icons';

const FPS = 24;

export function timecode(seconds) {
  const tenths = Math.floor(Math.max(0, seconds) * 10);
  return String(Math.floor(tenths / 600)).padStart(2, '0') + ':' +
    String(Math.floor(tenths / 10) % 60).padStart(2, '0') + '.' + tenths % 10;
}

function PreviewMonitor({name, version, enabled, playing, togglePlayback, reportError, children}) {
  const frame=useRef(null);
  const [fullscreen,setFullscreen]=useState(false);
  useEffect(()=>{
    const update=()=>setFullscreen((document.fullscreenElement||document.webkitFullscreenElement)===frame.current);
    document.addEventListener('fullscreenchange',update);
    document.addEventListener('webkitfullscreenchange',update);
    return ()=>{
      document.removeEventListener('fullscreenchange',update);
      document.removeEventListener('webkitfullscreenchange',update);
    };
  },[]);

  async function toggleFullscreen() {
    const container=frame.current;
    try{
      if(fullscreen){
        const exit=document.exitFullscreen||document.webkitExitFullscreen;
        await exit.call(document);
      }else{
        const enter=container.requestFullscreen||container.webkitRequestFullscreen;
        if(enter){
          try{await enter.call(container);return;}catch{}
        }
        const video=container.querySelector('video:not([hidden])');
        if(!video?.webkitEnterFullscreen)throw new Error();
        video.webkitEnterFullscreen();
      }
    }catch{reportError('当前浏览器无法打开'+name+'全屏。');}
  }
  const label=(fullscreen?'退出':'打开')+name+'全屏';
  return <figure>
    <figcaption>{name} {version&&<Tag color="blue">V{version}</Tag>}</figcaption>
    <div ref={frame} className="episode-monitor-frame">
      {children}
      <div className="episode-monitor-actions">
        {fullscreen&&<Button aria-label={playing?'暂停':'播放'} title={playing?'暂停':'播放'}
          icon={playing?<PauseOutlined/>:<PlayCircleOutlined/>} onClick={togglePlayback}/>}
        <Button aria-label={label} title={label} disabled={!enabled&&!fullscreen}
          icon={fullscreen?<FullscreenExitOutlined/>:<FullscreenOutlined/>} onClick={toggleFullscreen}/>
      </div>
    </div>
  </figure>;
}

export function SegmentTrack({track, cursor, segmentIndex, canPlay, seek, shotTrack=false}) {
  const scroll=useRef(null);
  const [edges,setEdges]=useState({left:false,right:false});
  const widths=track.map(part=>Math.max(153,Math.round(part.seconds*14)));
  function updateEdges(){
    const node=scroll.current;
    if(!node)return;
    const left=node.scrollLeft>1;
    const right=node.scrollLeft+node.clientWidth<node.scrollWidth-1;
    setEdges(old=>old.left===left&&old.right===right?old:{left,right});
  }
  useEffect(()=>{
    const node=scroll.current;
    const observer=new ResizeObserver(updateEdges);
    observer.observe(node);
    observer.observe(node.firstElementChild);
    updateEdges();
    return ()=>observer.disconnect();
  },[]);
  useEffect(()=>{
    const node=scroll.current;
    const card=node.querySelector('[aria-pressed=true]')?.parentElement;
    if(!card)return;
    const start=card.offsetLeft;
    const end=start+card.offsetWidth;
    if(start<node.scrollLeft||end>node.scrollLeft+node.clientWidth){
      node.scrollTo({left:Math.max(0,start-12),behavior:'smooth'});
    }
  },[segmentIndex]);
  function move(direction){
    const node=scroll.current;
    node.scrollBy({left:direction*Math.max(160,node.clientWidth*.75),behavior:'smooth'});
  }
  return <>
    <div className="episode-track-heading">
      <h3>{shotTrack?'镜头时间线':'成片时间线'}</h3>
      <Space size={4}>
        <Button size="small" aria-label="向前滚动分段" title="向前滚动分段" icon={<LeftOutlined/>}
          disabled={!edges.left} onClick={()=>move(-1)}/>
        <Button size="small" aria-label="向后滚动分段" title="向后滚动分段" icon={<RightOutlined/>}
          disabled={!edges.right} onClick={()=>move(1)}/>
      </Space>
    </div>
    <div ref={scroll} className="episode-track-scroll" aria-label={shotTrack?'本集镜头轨道':'本集分段轨道'} onScroll={updateEdges}>
      <div className="episode-track" style={{gridTemplateColumns:widths.map(width=>`minmax(${width}px, ${width}fr)`).join(' ')}}>
        {track.map(({job,take,start,end},i)=>{
          const isCurrent=i===segmentIndex;
          const label=job.video_status==='running'?'生成中':job.video_status==='waiting'?'排队中':
            take?(shotTrack?'已生成':'V'+take.number):job.segment_error?'生成失败':'待生成';
          const range=timecode(start)+' – '+timecode(end);
          const partTitle=shotTrack?(job.label||'镜头 '+(i+1)):'第 '+(i+1)+' 段';
          const title=partTitle+' · '+range+' · '+label;
          const progress=Math.max(0,Math.min(1,(cursor-start)/(end-start)));
          return <div className="episode-track-cell" key={job.start}>
            <button type="button" className={take?'episode-take episode-take-ready':'episode-take'}
              aria-label={title} title={title} aria-pressed={isCurrent} disabled={!canPlay} onClick={()=>seek(start)}>
              <span className="episode-take-header"><strong>{partTitle}</strong><span className="episode-take-state">{label}</span></span>
              <span className="episode-take-range">{range}</span>
            </button>
            {isCurrent&&<span className="episode-playhead" aria-hidden="true" style={{left:(progress*100)+'%'}}/>}
          </div>;
        })}
      </div>
    </div>
  </>;
}

export default function EpisodeTimeline({episode, run, path, request, openSegment}) {
  const source = useRef(null);
  const players = useRef(new Map());
  const position = useRef(0);
  const [cursor, setCursor] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [sourceReady, setSourceReady] = useState(false);
  const [playError, setPlayError] = useState('');
  const [exportError, setExportError] = useState('');
  const [exporting, setExporting] = useState(false);
  const [exported, setExported] = useState(null);
  const base = path + '/' + run.id + '/episodes/' + episode.id;
  const jobs = episode.jobs;
  const clipUrl = (job,take) => take ? base+'/jobs/'+job.start+'/versions/'+take.id+'/file' : null;
  let targetFrames=0;
  const track=jobs.map(job=>{
    const take=job.versions?.items?.find(item=>item.id===job.versions.selected);
    const frames=take ? take.frames||job.frames : job.duration*FPS;
    const start=targetFrames/FPS;
    targetFrames+=frames;
    return {job,take,start,end:targetFrames/FPS,seconds:frames/FPS,url:clipUrl(job,take)};
  });
  const total = targetFrames/FPS;
  const readyCount = track.filter(part=>part.take).length;
  const canPlay=sourceReady||readyCount>0;
  const [audio, setAudio] = useState(() => readyCount ? 'localized' : 'source');
  const indexAt=seconds=>{
    const index=track.findIndex(part=>seconds<part.end);
    return index<0?track.length-1:index;
  };
  const segmentIndex=indexAt(cursor);
  const current=track[segmentIndex];
  const selection = track.map(part=>part.take?.id || '').join('/');
  const download = exported?.selection === selection ? exported.url : null;
  const outputUrl=current?.url;
  const nextUrl=track[segmentIndex+1]?.url;

  function updatePosition(seconds){
    position.current=Math.max(0,Math.min(seconds,total));
    setCursor(position.current);
  }

  function syncPlayback(seconds, force, runPlayback=playing) {
    const part=track[indexAt(seconds)];
    if(!part)return;
    const offset=Math.min(part.seconds,Math.max(0,seconds-part.start));
    const localized=players.current.get(part.url);
    if(localized&&localized.readyState>0){
      if(force) localized.currentTime=Math.min(offset,localized.duration);
      if(runPlayback&&localized.paused&&!localized.ended) localized.play().catch(()=>{});
    }
    const original = source.current;
    if(!original||!sourceReady)return;
    const rate=part.job.frames/FPS/part.seconds;
    const desired=Math.min(original.duration,part.job.start/FPS+offset*rate);
    if(force||Math.abs(original.currentTime-desired)>.12) original.currentTime=desired;
    if(runPlayback&&rate>=.25&&rate<=4&&(!part.url||localized?.readyState>=3)){
      original.playbackRate=rate;
      if(original.paused) original.play().catch(()=>{});
    }else original.pause();
  }

  function pausePlayback(){
    source.current?.pause();
    players.current.forEach(player=>player.pause());
    setPlaying(false);
  }

  function seek(seconds) {
    if (!canPlay) return;
    setPlayError('');
    updatePosition(seconds);
    syncPlayback(position.current,true);
  }

  function togglePlayback() {
    if (!canPlay) return;
    setPlayError('');
    if (playing) {
      pausePlayback();
      return;
    }
    if(position.current>=total-1/FPS) updatePosition(0);
    syncPlayback(position.current,true,true);
    setPlaying(true);
  }

  useEffect(() => {
    const player = players.current.get(outputUrl);
    updatePosition(position.current);
    syncPlayback(position.current,true);
    return ()=>player?.pause();
  }, [outputUrl,segmentIndex,playing,sourceReady,selection,total]);

  useEffect(() => {
    if (!playing || !current) return;
    let previous=performance.now();
    const timer = window.setInterval(()=>{
      const now=performance.now();
      const part=track[indexAt(position.current)];
      const player=players.current.get(part?.url);
      let next=position.current;
      if(part?.url){
        if(player?.ended) next=part.end;
        else if (player?.readyState>0&&!player.seeking) next=Math.min(part.end,part.start+player.currentTime);
      }else if(part) next=Math.min(part.end,next+(now-previous)/1000);
      previous=now;
      updatePosition(next);
      if(next>=total) pausePlayback();
      else if(part===track[indexAt(next)]) syncPlayback(next,false);
    }, 50);
    return () => window.clearInterval(timer);
  }, [playing, segmentIndex, total, selection, sourceReady]);

  async function merge() {
    setExportError('');
    setExporting(true);
    try {
      const result = await request(base + '/export', 'POST', {});
      const url = base + '/export/' + result.signature;
      setExported({selection, url});
    } catch (error) {
      setExportError(error.message);
    } finally {
      setExporting(false);
    }
  }

  if (!jobs.length) return <Alert type="info" showIcon title="分镜就绪后可在这里预览本集。"/>;
  return <section className="episode-timeline" aria-label={'第 '+episode.position+' 集时间线'}>
    <div className="episode-monitor-grid">
      <PreviewMonitor name="原片" enabled={sourceReady} playing={playing} togglePlayback={togglePlayback} reportError={setPlayError}>
        <video ref={source} aria-label="原片预览" src={base+'/source-video'} playsInline preload="auto" muted={audio!=='source'}
          onLoadedMetadata={()=>setSourceReady(true)}
          onError={()=>{setSourceReady(false);setPlayError('原片加载失败。');}}/>
      </PreviewMonitor>
      <PreviewMonitor name="转绘预览" version={current?.take?.number} enabled={!!outputUrl} playing={playing}
        togglePlayback={togglePlayback} reportError={setPlayError}>
        {[outputUrl,nextUrl].filter(Boolean).map(url=><video key={url} hidden={url!==outputUrl}
          ref={element=>{if(element)players.current.set(url,element);else players.current.delete(url);}}
          aria-label={url===outputUrl?'转绘视频预览':undefined} src={url} playsInline preload="auto"
          muted={url!==outputUrl||audio!=='localized'} onLoadedMetadata={()=>{if(url===outputUrl)syncPlayback(position.current,true);}}
          onCanPlay={()=>{if(url===outputUrl)syncPlayback(position.current,false);}}
          onError={()=>{if(url===outputUrl)setPlayError('当前转绘分段加载失败。');}}/>)}
        {!outputUrl&&<div className="episode-monitor-empty">第 {segmentIndex+1} 段待生成</div>}
      </PreviewMonitor>
    </div>
    <div className="episode-transport">
      <Space wrap>
        <Button type="primary" aria-label={playing?'暂停':'播放'} disabled={!canPlay} onClick={togglePlayback}
          icon={playing?<PauseOutlined/>:<PlayCircleOutlined/>}>{playing?'暂停':'播放'}</Button>
        <span className="episode-timecode" role="timer" aria-label="成片播放位置">{timecode(cursor)} / {timecode(total)}</span>
        <Segmented aria-label="播放音轨" value={audio} onChange={setAudio}
          options={[{label:'原片声音',value:'source'},{label:'转绘声音',value:'localized'},{label:'静音',value:'mute'}]}/>
      </Space>
      <Button disabled={!current} onClick={()=>{pausePlayback();openSegment(segmentIndex);}}>分段视频与提示词</Button>
    </div>
    <Slider ariaLabelForHandle="本集播放时间线" ariaValueTextFormatterForHandle={frame=>timecode(frame/FPS)}
      min={0} max={Math.round(total*FPS)} value={Math.round(cursor*FPS)}
      disabled={!canPlay} tooltip={{formatter:frame=>timecode(frame/FPS)}} onChange={frame=>seek(frame/FPS)}/>
    <SegmentTrack track={track} cursor={cursor} segmentIndex={segmentIndex} canPlay={canPlay} seek={seek}/>
    <div className="episode-transport episode-export">
      <span>第 {segmentIndex+1} / {jobs.length} 段 · 已选用 {readyCount} / {jobs.length} 段</span>
      <Space wrap>
        <Button aria-label={exporting?'正在合并':'合并整集'} loading={exporting} disabled={readyCount!==jobs.length}
          icon={<DownloadOutlined/>} onClick={merge}>
          {exporting?'正在合并':'合并整集'}
        </Button>
        {download&&<Button type="primary" href={download} download>下载 MP4</Button>}
      </Space>
    </div>
    {playError&&<Alert type="warning" title={playError}/>}
    {exportError&&<Alert type="error" title={exportError}/>}
  </section>;
}
