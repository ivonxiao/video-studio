import React, {useMemo, useState} from 'react';
import {Alert, Button, Empty, Image, Input, Modal, Tabs, Tag} from 'antd';
import {EditOutlined, HistoryOutlined, PictureOutlined, SearchOutlined} from '@ant-design/icons';
import {AssetVersionModal, VersionStatus, versionLabel} from './asset-version-modal.jsx';
import {ImagePreviewProvider} from './image-preview.jsx';
import OutfitEditor from './script-outfit-editor.jsx';
import {outfitAvailability} from './script-outfits.js';
import {appPath} from './app-path.js';

const PROMPT_LIMIT = 6000;

export const ASSET = {character:'角色', outfit:'服装造型', location:'场景', prop:'道具'};
const STATUSES = {missing:'待出图', waiting:'等待核准基础形象', ready:'待核准', approved:'已核准',
  running:'出图中', queued:'已排队', stopped:'已暂停', failed:'出图失败'};

function promptFor(run, asset) {
  return run.asset_templates[asset.kind].replace('{description}',()=>asset.description);
}

export function AssetGallery({review, base, allow, busy, run, onSave, episode, compact=false}) {
  const [filter,setFilter] = useState('all');
  const [query,setQuery] = useState('');
  const [image,setImage] = useState(null);
  const [historyId,setHistoryId] = useState(null);
  const [editSource,setEditSource] = useState(null);
  const [note,setNote] = useState('');
  const [actor,setActor] = useState(null);
  const [draft,setDraft] = useState(null);
  const [failure,setFailure] = useState(null);
  const [pending,setPending] = useState(null);
  const searchable = review.assets.filter(asset=>asset.name.toLowerCase().includes(query.trim().toLowerCase()));
  const labels = ['all',...Object.keys(ASSET)].map(key=>({key,label:
    (key==='all'?'全部资产':ASSET[key])+' '+searchable.filter(asset=>key==='all'||asset.kind===key).length}));
  const displayed = searchable.filter(asset=>filter==='all'||asset.kind===filter);
  const queue = run.asset_queue || [];
  const paused = queue.length>0 && ['stopped','failed'].includes(run.state);
  const parents = new Set(run.assets.filter(item=>queue.includes(item.id)).map(item=>item.parent));
  const locked = asset=>!allow || queue.includes(asset.id);
  const canDraw = asset=>!locked(asset) && !paused && !run.stopping && !parents.has(asset.id)
    && !queue.includes(asset.parent) && review.eligible(asset);
  const selected = draft && review.assets.find(asset=>asset.id===draft.id);
  const imageUrl = (asset,version)=>appPath(base+'/assets/'+asset.id+'?v='+(version?.version ?? asset.image_revision ?? 0));
  const history = review.assets.find(asset=>asset.id===historyId);
  const editing = editSource && review.assets.find(asset=>asset.id===editSource.id);
  const outfits = useMemo(() => compact ? null : outfitAvailability(run), [compact, run]);
  const canEditOutfits = allow && ['review','cancelled'].includes(run.state);

  async function createLook(values) {
    setPending('outfit');
    setFailure(null);
    try {
      await onSave(actor.id,values,'outfits');
      setActor(null);
      setFilter('outfit');
      setQuery('');
    } catch(error) {
      setFailure(error.message);
    } finally {
      setPending(null);
    }
  }

  function openEditor(asset,version) {
    setFailure(null);
    setNote('');
    setEditSource({id:asset.id, revision:asset.revision||0, version});
  }

  async function submitImageEdit() {
    setPending('edit');
    setFailure(null);
    try {
      await onSave(editSource.id,{action:'edit',revision:editSource.revision,
        image_revision:editSource.version.version,note:note.trim()},'versions');
      setEditSource(null);
    } catch(error) {
      setFailure(error.message);
    } finally {
      setPending(null);
    }
  }

  function edit(asset,redraw) {
    setFailure(null);
    setDraft({id:asset.id,revision:asset.revision||0,prompt:asset.prompt??promptFor(run,asset),redraw});
  }
  async function submit(generate) {
    setPending(generate?'draw':'save');
    setFailure(null);
    try {
      await onSave(draft.id,{prompt:draft.prompt.trim(),revision:draft.revision,generate});
      setDraft(null);
    } catch (error) {
      setFailure(error.message);
    } finally {
      setPending(null);
    }
  }

  function tile(asset) {
    const available = review.eligible(asset);
    const slot = queue.indexOf(asset.id);
    const status = slot>=0 ? paused ? (slot===0 && run.state==='failed'?'failed':'stopped')
      : run.active_asset===asset.id?'running':'queued'
      : asset.approved && asset.ready ? 'approved' : asset.ready ? 'ready' : available ? 'missing' : 'waiting';
    const parent = review.assets.find(item=>item.id===asset.parent);
    const versions = asset.version_history || [];
    const current = versions.find(version=>version.current);
    const candidate = current?.status==='ready' ? null : versions.find(version=>!version.current && version.status==='ready');
    const previews = [current,candidate].filter(Boolean);
    const changed = current?.generation_mode!=='edit' && asset.ready && asset.image_prompt && asset.prompt && asset.image_prompt!==asset.prompt;
    const canBindOutfit = outfits?.editable.has(asset.id);
    return <article className="drama-asset-tile" key={asset.id} aria-label={asset.name}>
      <div className="drama-asset-visual">
        {previews.length ? previews.map(version=><button key={version.version} type="button" className="drama-asset-open"
          aria-label={'放大查看'+asset.name+' · '+versionLabel(version)}
          onClick={()=>setImage({src:imageUrl(asset,version),name:asset.name})}>
          <img src={imageUrl(asset,version)} alt="" loading="lazy"/>
          <span className="asset-version-caption"><VersionStatus version={version}/><small>{versionLabel(version)}</small></span>
        </button>) : <span className="drama-asset-placeholder"><PictureOutlined/><span>{STATUSES[status]}</span></span>}
      </div>
      <div className="drama-asset-info">
        <div className="drama-asset-title"><h3>{asset.name}</h3>
          {(!asset.ready||slot>=0) && <Tag role="status" color={status==='failed'?'error':slot>=0?'processing':'default'}>
            {STATUSES[status]}</Tag>}</div>
        <p className="form-hint">{ASSET[asset.kind]}{parent?' · 基础形象 '+parent.name:''}</p>
        <p className="drama-asset-description">{asset.prompt && <strong>解析时的描述　</strong>}{asset.description}</p>
        {status==='failed' ? <Alert type="error" title={run.error} showIcon/> :
          slot>=0 && asset.approved ? <p className="form-hint">新图核准后才会用于制作。</p> :
          changed ? <p className="form-hint">提示词已修改，当前图仍为旧版。</p> :
          asset.stale && <p className="form-hint">基础形象已更换，需重新出图。</p>}
        <div className="drama-asset-actions">
          {versions.length>0 && <Button size="small" icon={<HistoryOutlined/>}
            onClick={()=>setHistoryId(asset.id)}>版本管理（{versions.length}）</Button>}
          {current && <Button size="small" disabled={busy||!canDraw(asset)||!!current.error}
            onClick={()=>openEditor(asset,current)}>图片编辑</Button>}
          <Button size="small" icon={<EditOutlined/>} disabled={busy || !run.asset_templates}
            onClick={()=>edit(asset,false)}>{locked(asset)?'查看提示词':'编辑提示词'}</Button>
          <Button size="small" loading={status==='running'} disabled={busy || !canDraw(asset)}
            onClick={()=>edit(asset,true)}>{versions.length?'重新生成':'生成参考图'}</Button>
          {!compact && asset.kind==='character' && <Button size="small"
            disabled={busy || !canEditOutfits || !canBindOutfit}
            onClick={()=>{setFailure(null);setActor(asset);}}>新增造型</Button>}
        </div>
        {outfits && asset.kind==='character' && !canBindOutfit && ['review','cancelled','complete'].includes(run.state) &&
          <p className="form-hint">{outfits.appearances.has(asset.id) ?
            '当前分段方案的出镜段已提交或生成。可到「分集交付」切换到有待制作段的方案后换装。' :
            '当前分段方案没有引用此角色的段落。'}</p>}
      </div>
    </article>;
  }

  return <div className={compact?'drama-asset-review compact':'drama-asset-review'}>
    {!compact && <div className="drama-asset-filters">
      <Tabs activeKey={filter} items={labels} onChange={setFilter}/>
      <Input aria-label="搜索资产" prefix={<SearchOutlined/>} placeholder="搜索资产名称" value={query}
        onChange={event=>setQuery(event.target.value)} allowClear/>
    </div>}
    {displayed.length ? <div className="drama-asset-catalog">{displayed.map(tile)}</div>
      : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={query?'没有匹配的资产':'当前范围没有已登记的参考资产'}/>}
    {image && <Image src={image.src} alt={image.name} style={{display:'none'}}
      preview={{open:true,onOpenChange:open=>{if (!open) setImage(null);}}}/>}
    {history && <ImagePreviewProvider><AssetVersionModal asset={history} busy={busy}
      imageUrl={version=>imageUrl(history,version)} onClose={()=>setHistoryId(null)}
      editable={!locked(history)&&!queue.includes(history.parent)&&!parents.has(history.id)}
      canEdit={canDraw(history)} onEdit={version=>openEditor(history,version)}
      onChange={(version,action)=>onSave(history.id,{action,revision:history.revision||0,
        image_revision:version.version},'versions')}/></ImagePreviewProvider>}
    {editing && <Modal open title={editing.name+' · 图片编辑'} width={560}
      onCancel={()=>{if(!pending)setEditSource(null);}} cancelText="取消" okText={queue.length?'加入编辑队列':'提交图片编辑'}
      confirmLoading={pending==='edit'} okButtonProps={{disabled:busy||!canDraw(editing)||!note.trim()}}
      onOk={submitImageEdit}>
      <div className="drama-edit-source">
        <Image src={imageUrl(editing,editSource.version)} alt={editing.name+'编辑底图'}/>
        <span>{versionLabel(editSource.version)} · 编辑底图</span>
      </div>
      <label htmlFor="drama-edit-note">修改要求</label>
      <Input.TextArea id="drama-edit-note" value={note} disabled={!!pending} maxLength={PROMPT_LIMIT}
        autoSize={{minRows:3,maxRows:9}} placeholder="例如，把内搭改为白色，保留外套和人物五官"
        onChange={event=>setNote(event.target.value)}/>
      <p className="form-hint">只上传所选底图，按修改要求生成候选版。核准后才会用于制作，按图片模型实际调用计费。</p>
      {failure && <Alert type="error" showIcon title={failure}/>}
    </Modal>}
    {actor && <OutfitEditor actor={actor} run={run} episode={episode} busy={pending==='outfit'||busy}
      onCancel={()=>setActor(null)} onSave={createLook} failure={failure}/>}
    {selected && <Modal open width={740} title={selected.name+' · '+(draft.redraw&&selected.ready?'重新生成':draft.redraw?'出图设置':'资产提示词')}
      onCancel={()=>{if (!pending) setDraft(null);}} footer={null}>
      <div className="drama-prompt-head">
        {selected.ready && <Image width={144} src={imageUrl(selected)} alt={selected.name}/>}
        <div><p><strong>解析时的描述</strong>　{selected.description}</p>
          {draft.redraw && selected.ready && <p>按下方完整提示词重新生成。要基于现有图片修改，请使用「图片编辑」。</p>}
          {selected.kind==='character' && <p>要修正性别、年龄或外貌，请在下方提示词中替换冲突的描述，再保存并出图。只在换装时新增造型。</p>}
          {selected.parent && <p>使用已核准的角色基础形象作为参考。</p>}
          {run.assets.some(item=>item.parent===selected.id) && <p>核准新基础形象后，关联造型需要重新核对。</p>}
        </div>
      </div>
      <div className="drama-status-line">
        <label htmlFor="drama-prompt">完整出图提示词</label>
        {!locked(selected) && <Button type="link" size="small" disabled={!!pending}
          onClick={()=>setDraft({...draft,prompt:promptFor(run,selected)})}>恢复默认提示词</Button>}
      </div>
      <Input.TextArea id="drama-prompt" aria-describedby="drama-prompt-count" value={draft.prompt} readOnly={locked(selected)||!!pending}
        onChange={e=>setDraft({...draft,prompt:e.target.value})} maxLength={PROMPT_LIMIT} autoSize={{minRows:6,maxRows:13}}/>
      <div className="drama-prompt-count" id="drama-prompt-count">{draft.prompt.length} / {PROMPT_LIMIT}</div>
      <p className="form-hint drama-prompt-note">仅保存会更新下次出图使用的提示词，已生成视频保持不变。提交出图只生成这张图，按模型实际调用计费，新图需重新核准。</p>
      {failure && <Alert type="error" showIcon title={failure}/>}
      <div className="drama-modal-footer">
        <Button disabled={!!pending} onClick={()=>setDraft(null)}>返回</Button>
        {!locked(selected) && <>
          <Button loading={pending==='save'} disabled={busy||!draft.prompt.trim()} onClick={()=>submit(false)}>仅保存</Button>
          <Button type="primary" loading={pending==='draw'} disabled={busy||!canDraw(selected)||!draft.prompt.trim()}
            onClick={()=>submit(true)}>{queue.length?'保存并排队出图':'保存并出图'}</Button>
        </>}
      </div>
    </Modal>}
  </div>;
}
