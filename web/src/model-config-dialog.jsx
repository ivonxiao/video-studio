import React from 'react';
import {Alert,Form,Modal} from 'antd';

export default function ModelConfigDialog({title,form,initialValues,onSave,onChange,onClose,busy,error,
  notice,loading=false,actions,children}){
  return <Modal open title={title} width={840} okText="保存配置" cancelText="取消"
    styles={{body:{maxHeight:'68vh',overflowY:'auto'}}}
    confirmLoading={busy==='save'} closable={!busy} keyboard={!busy} mask={{closable:!busy}}
    okButtonProps={{disabled:loading||!!busy}} cancelButtonProps={{disabled:!!busy}}
    onCancel={onClose} onOk={()=>form.submit()}
    footer={actions?(_, {OkBtn,CancelBtn})=><>{actions}<CancelBtn/><OkBtn/></>:undefined}>
    <Form name="model-config" className="model-config-form" form={form} layout="vertical" initialValues={initialValues} disabled={!!busy}
      onFinish={onSave} onValuesChange={onChange} requiredMark={false}>
      {children}
      {error&&<Alert type="error" showIcon title={error}/>}
      {notice&&<Alert type="success" showIcon title={notice}/>}
    </Form>
  </Modal>;
}
