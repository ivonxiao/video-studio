import React,{createContext,useContext,useState} from 'react';
import {Modal} from 'antd';

const ImagePreview = createContext(null);

export function PreviewButton({src,title,children,text=false,doubleClick=false}){
  const open=useContext(ImagePreview);
  const preview=()=>open({src,title});
  return <button type="button" className={text?'preview-trigger preview-link':'preview-trigger'}
    aria-label={'查看大图 · '+title} title={doubleClick?'双击查看大图':undefined}
    onClick={event=>{if(!doubleClick||event.detail===0)preview();}} onDoubleClick={doubleClick?preview:undefined}>{children}</button>;
}

export function ImagePreviewProvider({children}){
  const [image,setImage]=useState(null);
  return <ImagePreview.Provider value={setImage}>
    {children}
    <Modal open={!!image} title={image?.title} footer={null} width={1000} centered
      onCancel={()=>setImage(null)}>
      {image&&<img className="asset-preview-large" src={image.src} alt={image.title}/>}
    </Modal>
  </ImagePreview.Provider>;
}
