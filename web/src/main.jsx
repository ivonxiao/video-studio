import React from 'react';
import { createRoot } from 'react-dom/client';
import {ConfigProvider} from 'antd';
import ModelSettings from './model-settings.jsx';
import zhCN from 'antd/locale/zh_CN';
import Workbench from './workbench.jsx';
import {appPath} from './app-path.js';
import './style.css';

const theme = {
  token: {
    colorPrimary: '#002FA7',
    colorText: '#18181b',
    colorBorder: '#d8d8dd',
    borderRadius: 5,
    controlHeight: 38,
    fontFamily: '"Helvetica Neue", "PingFang SC", Arial, sans-serif',
  },
};

async function api(path, method, body, signal) {
  const response = await fetch(appPath(path), {
    method, signal,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const result = await response.json().catch(() => null);
  if (!response.ok) {
    const error=new Error(result?.detail || '请求失败，请重试');
    error.status=response.status;
    throw error;
  }
  return result;
}

const settingsPage = window.location.pathname === appPath('/settings/models');
createRoot(document.getElementById('root')).render(
  <ConfigProvider theme={theme} locale={zhCN} button={{ autoInsertSpace:false }}>
    {settingsPage ? <ModelSettings request={api}/> : <Workbench request={api}/>}
  </ConfigProvider>
);
