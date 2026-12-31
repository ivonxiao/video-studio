import React, {useMemo, useState} from 'react';
import {Alert, Button, Checkbox, Collapse, Form, Input, Modal, Pagination, Select, Space} from 'antd';
import {outfitAppearances} from './script-outfits.js';

const PAGE_SIZE = 12;

function SceneSegments({entries, selection, busy}) {
  const [page, setPage] = useState(1);
  const current = Math.min(page, Math.ceil(entries.length / PAGE_SIZE));
  const visible = entries.slice((current - 1) * PAGE_SIZE, current * PAGE_SIZE);
  return <>
    {visible.map(item => <div className="drama-outfit-row" key={item.key}>
      {selection([item], <span>
        <strong>{item.cuts.map(cut => cut.title).join(' · ')}</strong>
        <span className="form-hint">　{item.merged ? '合并段 ' : '镜头 '}{item.range}</span>
        {item.cuts.map(cut => <span className="drama-outfit-source" key={cut.number}>
          {item.merged && !cut.parts && '镜头 ' + cut.number + '　'}{cut.source || cut.direction}
        </span>)}
      </span>)}
    </div>)}
    {entries.length > PAGE_SIZE && <Pagination className="drama-outfit-pagination" size="small"
      current={current} total={entries.length} pageSize={PAGE_SIZE} showSizeChanger={false}
      disabled={busy} onChange={setPage}/>}
  </>;
}

export default function OutfitEditor({run,actor,episode,onCancel,onSave,busy,failure}) {
  const appearances=useMemo(()=>outfitAppearances(run,actor.id),[run,actor.id]);
  const [position,setPosition]=useState(episode);
  const [checked,setChecked]=useState(new Set());
  const page=appearances.find(ep=>ep.position===position)||appearances[0];
  const chosen=appearances.flatMap(ep=>ep.entries.filter(item=>checked.has(item.key)));
  const count=entries=>entries.filter(item=>checked.has(item.key)).length;
  const affected=chosen.filter(item=>item.hasPrompt).length;
  function selection(entries,label){
    const selected=count(entries);
    return <Checkbox disabled={busy} checked={selected===entries.length} indeterminate={selected>0&&selected<entries.length}
      onChange={event=>{
        const select = event.target.checked;
        setChecked(previous => {
          const next=new Set(previous);
          for(const item of entries){
            if(select)next.add(item.key);
            else next.delete(item.key);
          }
          return next;
        });
      }}>{label}</Checkbox>;
  }
  return <Modal open width={800} title={actor.name+' · 新增服装造型'} footer={null} closable={!busy}
    onCancel={()=>{if(!busy)onCancel();}}>
    <p className="form-hint">同一角色需要换装时使用。沿用核准的脸和体型，只替换所选段落的服装参考图。</p>
    {!page ? <Alert type="info" showIcon title="当前分段方案没有可换装的出镜段"
      description="可到「分集交付」切换到有待制作段的方案后换装。"/> :
    <Form className="drama-outfit-form" layout="vertical" disabled={busy}
      onFinish={values=>onSave({...values,shots:chosen.map(item=>[item.position,item.number])})}>
      <Form.Item name="name" label="造型名称" rules={[{required:true,whitespace:true,message:'请填写造型名称'}]}>
        <Input maxLength={60} placeholder="例如，深色居家服"/>
      </Form.Item>
      <Form.Item name="description" label="服装描述" rules={[{required:true,whitespace:true,message:'请填写服装描述'}]}>
        <Input.TextArea rows={2} maxLength={1400} placeholder="描述服装颜色、款式、材质及配饰"/>
      </Form.Item>
      <div className="drama-status-line">
        <Space wrap>
          <strong>{actor.name}的出镜段落</strong>
          {appearances.length>1?<Select aria-label="选择换装分集" value={page.position} onChange={setPosition}
            style={{minWidth:180}} placeholder="搜索集数或标题" notFoundContent="没有匹配的出镜分集"
            showSearch={{filterOption:(input,option)=>option.searchText.includes(input.replace(/\s/g,'').toLowerCase())}}
            options={appearances.map(ep=>({value:ep.position,label:ep.title+' · 已选 '+count(ep.entries)+'/'+ep.entries.length,
              searchText:(ep.title+' 第'+ep.position+'集').replace(/\s/g,'').toLowerCase()}))}/>
            :<span>{page.title}</span>}
        </Space>
        {selection(page.entries,'全选本集（'+page.entries.length+' 段）')}
      </div>
      <Collapse key={page.position} className="drama-outfit-scenes" accordion destroyOnHidden collapsible="header"
        defaultActiveKey={page.groups.length===1 ? page.groups[0].key : undefined}
        items={page.groups.map(group=>({
          key:group.key,
          label:<div className="drama-outfit-group">
            <strong>{group.place}</strong>
            <span>{group.look} · 已选 {count(group.entries)} / {group.entries.length} 段</span>
          </div>,
          extra:selection(group.entries,'全选本组'),
          children:<SceneSegments entries={group.entries} selection={selection} busy={busy}/>,
        }))}/>
      <p className="form-hint">切换分集会保留已选段落。同一合并段内该角色沿用一套造型。</p>
      {affected>0 && <Alert type="warning" showIcon title={affected+' 段已有提示词，换装后需重新生成或核对。'}/>}
      {failure && <Alert type="error" showIcon title={failure}/>}
      <div className="drama-modal-footer">
        <span role="status">共选中 {chosen.length} 段</span>
        <Button onClick={onCancel} disabled={busy}>取消</Button>
        <Button type="primary" disabled={!chosen.length} htmlType="submit" loading={busy}>保存并应用造型</Button>
      </div>
    </Form>}
  </Modal>;
}
