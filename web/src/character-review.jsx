import React,{useEffect,useState} from 'react';
import {Alert,Button,Modal,Select,Space,Spin,Table} from 'antd';
import {PreviewButton} from './image-preview.jsx';
import {ReferenceImage} from './storyboard.jsx';
import {useRecentResult} from './result-notice.js';

export default function CharacterReview({asset,initialTarget,assets,episodes,base,revision,request,command,busy,
  onCancel,onDone}){
  const [target,setTarget]=useState(initialTarget||'');
  const [editing,setEditing]=useState(null);
  const [owner,setOwner]=useState('');
  const [selected,setSelected]=useState([]);
  const [focusedRow,setFocusedRow]=useState(null);
  const [episodeFilter,setEpisodeFilter]=useState(null);
  const [shotFilter,setShotFilter]=useState(null);
  const [response,setResponse]=useState(null);
  const [error,setError]=useState('');
  const [attempt,setAttempt]=useState(0);
  const [savedAt,setSavedAt]=useState(null);
  const savedRecently=useRecentResult(savedAt);
  const catalog=new Map(assets.map(a=>[a.candidate,a]));
  const byEpisode=new Map(episodes.map(e=>[e.id,e]));
  const roles=assets.filter(a=>a.kind==='characters'&&!a.parent);
  const current=editing||asset;
  const reviewUrl=base+'/characters/'+current.candidate+'/appearances';
  const url=editing?reviewUrl:target?reviewUrl+'?against='+target:null;
  const query=url&&url+'#'+revision+'/'+attempt;
  useEffect(()=>{
    if(!url)return;
    let active=true;
    request(url).then(
      data=>{if(active)setResponse({query,data});},
      error=>{if(active)setResponse({query,error:error.message});},
    );
    return ()=>{active=false;};
  },[request,url,query]);

  const result=response?.query===query?response.data:null;
  const loadError=response?.query===query?response.error:null;
  const stale=result&&result.revision!==revision;
  const loading=!!url&&!result&&!loadError;
  const conflictFrames=result?.conflicts||[];
  const appearances=result?.appearances||[];
  const selectedIds=new Set(selected);
  const selectedRows=appearances.filter(row=>selectedIds.has(row.row));
  const focused=appearances.find(row=>row.row===focusedRow);
  const focusedGroup=focused?.look&&focused.look===editing?.candidate?appearances.filter(row=>
    row.episode===focused.episode&&row.original_name===focused.original_name):[];
  const evidenceEpisodes=new Set(appearances.map(row=>row.episode));
  const episodeOptions=episodes.filter(ep=>evidenceEpisodes.has(ep.id)).map(ep=>({value:ep.id,label:'第 '+ep.position+' 集'}));
  const visibleEpisode=episodeFilter||(episodeOptions.length===1?episodeOptions[0].value:null);
  const episodeRows=visibleEpisode?appearances.filter(row=>row.episode===visibleEpisode):appearances;
  const shotOptions=visibleEpisode?[...new Set(episodeRows.map(row=>row.index))].sort((a,b)=>a-b)
    .map(index=>({value:index,label:'第 '+(index+1)+' 段'})):[];
  const visibleRows=shotFilter==null?episodeRows:episodeRows.filter(row=>row.index===shotFilter);
  const currentOwner=editing?.parent||current.candidate;
  const roleOptions=roles.filter(a=>a.candidate!==currentOwner).map(a=>({
    value:a.candidate,label:a.name+' · '+timeLabel(a),
  }));
  const pickedRole=catalog.get(target);
  const rowId=editing?owner:target;
  const canSubmit=!!result&&!stale&&!loading&&!conflictFrames.length&&!!rowId&&(!editing||!!selectedRows.length);

  function timeLabel(row){
    const position=byEpisode.get(row.episode)?.position;
    return '第 '+position+' 集'+(row.sample==null?'':' '+(row.sample/24).toFixed(2)+' 秒');
  }
  function crop(row,box,label){
    const src=base+'/episodes/'+row.episode+(row.sample==null?'/source-frame/'+row.index:'/evidence/'+row.sample);
    return <PreviewButton src={src} title={label+' · '+timeLabel(row)} doubleClick>
      <span className="asset-thumb"><ReferenceImage href={src} label={label} box={box} episode={byEpisode.get(row.episode)}/></span>
    </PreviewButton>;
  }
  function reviewSide(role,label){
    return <div className="asset-cell">
      {crop(role,role.rect,role.name)}
      <span><small>{label}</small><strong>{role.name}</strong><small>{timeLabel(role)}</small></span>
    </div>;
  }
  function startCorrection(row){
    setEditing(catalog.get(row.look)||catalog.get(row.identity));
    setSelected([row.row]);
    setFocusedRow(row.row);
    setEpisodeFilter(row.episode);
    setShotFilter(null);
    setError('');
    setOwner('');
  }
  function returnToMerge(){
    setEditing(null);
    setError('');
    setOwner('');
    setSelected([]);
    setFocusedRow(null);
    setEpisodeFilter(null);
    setShotFilter(null);
  }
  function close(){
    if(busy)return;
    if(!editing){onCancel();return;}
    returnToMerge();
  }
  async function submit(){
    setError('');
    const options={source:current.candidate,target:rowId,revision:result.revision};
    if(editing)options.appearance_rows=selectedRows.map(row=>row.row);
    const action=editing?'reassign_appearances':'merge_characters';
    if(!await command(action,options,e=>setError(e.message)))return;
    const label=editing?'已修正 '+selectedRows.length+' 条出场归属':'已将「'+asset.name+'」归集到「'+pickedRole.name+'」';
    onDone(label);
    if(editing){setSavedAt(new Date().toISOString());returnToMerge();}
    else onCancel();
  }
  return <Modal open width={780} title={editing?'修正出场归属':'归集重复角色'} onCancel={close} onOk={submit}
    okText={editing?'关联出场':'确认归集'} cancelText={editing?'返回归集':'取消'}
    confirmLoading={busy} okButtonProps={{disabled:!canSubmit}} cancelButtonProps={{disabled:busy}}>
    <Space orientation="vertical" size="middle" className="character-review">
      {!editing&&savedRecently&&<Alert type="success" showIcon title="出场归属已修正"/>}
      {error&&<Alert type="error" showIcon title={error}/>}
      {loadError&&<Alert type="error" showIcon title={loadError}
        action={<Button size="small" onClick={()=>setAttempt(v=>v+1)}>重试</Button>}/>}
      {stale&&<Alert type="warning" showIcon title="资产计划已更新，请刷新后重试。"/>}
      {editing?<>
        <label className="character-field">关联到
          <Select aria-label="正确角色" placeholder="选择正确角色" showSearch optionFilterProp="label"
            className="character-role-select" value={owner||undefined} options={roleOptions}
            disabled={busy} onChange={value=>{setOwner(value);setError('');}}/>
        </label>
        {focused?<div className="character-focused">
          <div className="asset-cell">
            {crop(focused,focused.box,editing.name)}
            <span><strong>{timeLabel(focused)} · 第 {focused.index+1} 段</strong>
              <small>当前归属 · {editing.name}</small>
              {focused.original_name&&<small>原识别 · {focused.original_name}</small>}</span>
          </div>
          <Space wrap>
            {focusedGroup.length>1&&(selectedRows.length>1?
              <Button size="small" disabled={busy} onClick={()=>setSelected([focused.row])}>仅关联这一条</Button>:
              <Button size="small" disabled={busy||!owner} onClick={()=>setSelected(focusedGroup.map(row=>row.row))}>
                选择本集同组 {focusedGroup.length} 条</Button>)}
            <Button size="small" disabled={busy} onClick={()=>setFocusedRow(null)}>查看其他出场</Button>
            <span>已选 {selectedRows.length} 条</span>
          </Space>
        </div>:owner&&appearances.length>0&&<>
          <strong>从「{editing.name}」选择出场</strong>
          <Space wrap>
            {episodeOptions.length>1&&<Select aria-label="按分集筛选" placeholder="全部分集" allowClear
              value={episodeFilter} options={episodeOptions} disabled={busy}
              onChange={value=>{setEpisodeFilter(value??null);setShotFilter(null);}}/>}
            {shotOptions.length>1&&<Select aria-label="按片段筛选" placeholder="全部片段" allowClear showSearch optionFilterProp="label"
              value={shotFilter} options={shotOptions} disabled={busy} onChange={value=>setShotFilter(value??null)}/>}
          </Space>
          <Space wrap>
            <Button size="small" disabled={busy||visibleRows.every(row=>selectedIds.has(row.row))}
              onClick={()=>setSelected([...new Set([...selected,...visibleRows.map(row=>row.row)])])}>选择当前 {visibleRows.length} 条</Button>
            <Button size="small" disabled={busy||!selectedRows.length}
              onClick={()=>setSelected([])}>取消选择</Button>
            <span>已选 {selectedRows.length} 条</span>
          </Space>
          <Table size="small" rowKey="row" key={visibleEpisode+'/'+shotFilter} dataSource={visibleRows}
            rowSelection={{selectedRowKeys:selected,preserveSelectedRowKeys:true,onChange:setSelected,getCheckboxProps:()=>({disabled:busy})}}
            pagination={{pageSize:6,hideOnSinglePage:true,showSizeChanger:false}}
            columns={[
              {title:'原片证据',render:(_,row)=>crop(row,row.box,catalog.get(row.look)?.name||editing.name)},
              {title:'出场',render:(_,row)=><><strong>{timeLabel(row)} · 第 {row.index+1} 段</strong>
                <div>{catalog.get(row.look)?.name}</div><small>{row.reason}</small></>},
            ]}/>
        </>}
        {result&&!appearances.length&&<Alert type="info" title="这个资产没有可修改的出场。"/>}
      </>:<>
        <div className="character-review-pair">
          {reviewSide(asset,'并入角色')}
          {pickedRole&&reviewSide(pickedRole,'保留角色')}
        </div>
        <Select aria-label="保留角色" placeholder="选择保留角色" showSearch optionFilterProp="label"
          className="character-role-select" value={target||undefined} options={roleOptions}
          disabled={busy} onChange={value=>{setTarget(value);setError('');}}/>
        <p>并入角色的所有出场和造型会归到保留角色，后续分镜会使用更新后的归属。</p>
        {!!conflictFrames.length&&<>
          <Alert type="warning" showIcon title={'发现 '+conflictFrames.length+' 处同框冲突'}
            description="请核对两个原片框对应的人物归属。"/>
          <Table size="small" rowKey={rows=>rows[0].row} dataSource={conflictFrames}
            pagination={{pageSize:3,hideOnSinglePage:true,showSizeChanger:false}}
            columns={[{title:'同一原片帧',render:(_,rows)=><><strong>{timeLabel(rows[0])}</strong>
              <div className="character-review-pair">
                {rows.map(row=><div key={row.row}>
                  <div className="asset-cell">
                    {crop(row,row.box,catalog.get(row.look)?.name||catalog.get(row.identity)?.name)}
                    <span>{catalog.get(row.look)?.name||catalog.get(row.identity)?.name}
                      {row.original_name&&<small>原识别 · {row.original_name}</small>}</span>
                  </div>
                  <Button type="link" size="small" onClick={()=>startCorrection(row)}>修正此出场</Button>
                </div>)}
              </div></>}]}/>
        </>}
      </>}
      {loading&&<Space><Spin size="small"/><span>{editing?'正在读取出场记录':'正在检查同框冲突'}</span></Space>}
    </Space>
  </Modal>;
}
