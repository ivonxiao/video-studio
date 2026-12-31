import React from 'react';
import {Space,Tag} from 'antd';
import {PreviewButton} from './image-preview.jsx';

export default function SegmentReferenceImages({references,images,path,draft,updating,heading,headingActions,emptyLabel}){
  const textAssets=(references.video_assets||[]).filter(asset=>asset.text_only);
  const title=heading || (draft?'草稿参考图顺序':'下次生成的参考图顺序');
  return <>
    {headingActions ? <div className="pane-title"><h3>{title}</h3>{headingActions}</div> : <h3>{title}</h3>}
    {updating?<p>草稿引用待核对</p>:references.reference_images?.length?<ol className="segment-reference-slots" aria-label={title}>
      {references.reference_images.map(ref=><li key={ref.label}>
        <strong>{ref.label}</strong>
        <span>{ref.name}</span>
        {ref.caption && <span className="form-hint">{ref.caption}</span>}
        <Space wrap size="small">{ref.asset_ids.map(id=>{
          const item=images[id];
          if(!item)return null;
          if(item.unavailable)return <Tag key={id}>待出图</Tag>;
          const src=item.previewUrl || path+'/images/'+item.version;
          return <PreviewButton src={src} title={item.name} key={id} doubleClick={!item.previewUrl}>
            <img loading="lazy" src={src} alt={item.name}/>
          </PreviewButton>;
        })}</Space>
      </li>)}
    </ol>:<p>{emptyLabel||'当前分段无参考图片。'}</p>}
    {!updating&&textAssets.length>0&&<p>文字参考　{textAssets.map(item=>item.name).join('、')}</p>}
  </>;
}
