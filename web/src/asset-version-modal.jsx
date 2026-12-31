import React,{useState} from 'react';
import {Alert,Button,Modal,Pagination,Popconfirm,Radio,Space,Tag} from 'antd';
import {PreviewButton} from './image-preview.jsx';

const versionModes={generate:'首次生成',edit:'图片编辑',regenerate:'重新生成'};
export const versionLabel=version=>'版本 '+version.number;
const isApproved=version=>version.current&&version.status==='approved';
export function VersionStatus({version}){
  if(isApproved(version))return <Tag color="green">当前核准版</Tag>;
  if(version.status==='ready')return <Tag color="gold">待核准</Tag>;
  return <Tag>历史版本</Tag>;
}

export function AssetVersionModal({asset,imageUrl,busy,editable,canEdit,onClose,onChange,onEdit}){
  const [historyPage,setHistoryPage]=useState(1);
  const [pickedVersion,setPickedVersion]=useState(asset.version_history[0]?.version);
  const [versionFailure,setVersionFailure]=useState('');
  const [versionRequest,setVersionRequest]=useState(null);
  const historyVersions=asset.version_history;
  const historyPageSize=12;
  const currentHistoryPage=Math.min(historyPage,Math.max(1,Math.ceil(historyVersions.length/historyPageSize)));
  const pageStart=(currentHistoryPage-1)*historyPageSize;
  const pageVersions=historyVersions.slice(pageStart,pageStart+historyPageSize);
  const choice=pageVersions.find(version=>version.version===pickedVersion);

  async function changeVersion(action){
    if(!choice||busy||!editable||versionRequest)return;
    setVersionFailure('');
    setVersionRequest(action);
    try{
      await onChange(choice,action);
      if(action==='delete')setPickedVersion(null);
      else onClose();
    }catch(error){
      setVersionFailure(error.message);
    }finally{
      setVersionRequest(null);
    }
  }

  return <Modal open title={asset.name+' · 版本管理'} width={860} centered
      styles={{body:{maxHeight:'60vh',overflowY:'auto'}}}
      onCancel={()=>{if(!versionRequest)onClose();}}
      footer={<div className="asset-version-actions">
        {choice?.error&&<Alert type="warning" showIcon title={choice.error}/>}
        {versionFailure&&<Alert type="error" showIcon title={versionFailure}/>}
        <div className="asset-version-toolbar">
          {choice&&!isApproved(choice)&&<Popconfirm key={choice.version} title={'删除'+versionLabel(choice)+'？'}
            description="删除后无法再从版本管理切回。" okText="删除" cancelText="取消" okButtonProps={{danger:true}}
            onConfirm={()=>changeVersion('delete')}>
            <Button type="text" danger aria-label="删除版本" disabled={busy||!editable} loading={versionRequest==='delete'}>删除</Button>
          </Popconfirm>}
          <Space wrap>
            <Button disabled={busy||!choice||!canEdit||!!choice.error} onClick={()=>{
              onEdit(choice);
              onClose();
            }}>以此版编辑</Button>
            <Button type="primary" disabled={busy||!editable||!choice||isApproved(choice)||!!choice.error}
              loading={versionRequest==='activate'}
              onClick={()=>changeVersion('activate')}>
              {!choice?'核准并使用':isApproved(choice)?'当前核准版':'核准并使用 '+versionLabel(choice)}
            </Button>
          </Space>
        </div>
      </div>}>
      {historyVersions.length===0&&<p>暂无图片版本</p>}
      <Radio.Group className="asset-version-history" aria-label="选择图片版本" value={pickedVersion}
        disabled={!!versionRequest} onChange={e=>setPickedVersion(e.target.value)}>
        {pageVersions.map(version=>{
          const label=versionLabel(version);
          const metadata=[versionModes[version.generation_mode],version.source_number&&'基于版本 '+version.source_number,
            version.generated_at&&new Date(version.generated_at).toLocaleString('zh-CN')].filter(Boolean);
          return <section key={version.version} aria-label={label}
            className={'asset-version'+(choice===version?' is-selected':'')}
            onClick={()=>{if(!versionRequest)setPickedVersion(version.version);}}>
            <div className="asset-version-caption"><Radio value={version.version}>{label}</Radio><VersionStatus version={version}/></div>
            <PreviewButton src={imageUrl(version)} title={label} doubleClick>
              <img loading="lazy" src={imageUrl(version)} alt={label}/>
            </PreviewButton>
            {metadata.length>0&&<small>{metadata.join(' · ')}</small>}
            {version.note&&<p className="asset-version-note">{version.note}</p>}
          </section>;
        })}
      </Radio.Group>
      {historyVersions.length>historyPageSize&&<Pagination size="small" current={currentHistoryPage} total={historyVersions.length}
        pageSize={historyPageSize} showSizeChanger={false} disabled={!!versionRequest} onChange={next=>{
          setHistoryPage(next);
          setPickedVersion(historyVersions[(next-1)*historyPageSize].version);
        }}/>}
    </Modal>;
}
