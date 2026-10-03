import React, { useCallback, useEffect, useRef, useState } from 'react';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import { useI18n } from '../i18n';
import { listMyFiles, myFileDownloadUrl, uploadMyFile, MyFile } from '../api/myFiles';

/**
 * The user's long-lived files (api/myFiles.ts). Listed when shown and on Refresh;
 * a download opens a five-minute presigned link; an upload goes to `uploads/`, where
 * the user-files agent is told to look.
 */
export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

const MyFiles: React.FC = () => {
  const { t } = useI18n();
  const [files, setFiles] = useState<MyFile[] | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const picker = useRef<HTMLInputElement>(null);

  const load = useCallback(async () => {
    setError('');
    try {
      setFiles(await listMyFiles());
    } catch (e: any) {
      setError(e?.message || t('myFiles.errorLoad'));
    }
  }, [t]);

  useEffect(() => { void load(); }, [load]);

  const onDownload = async (f: MyFile) => {
    try {
      window.open(await myFileDownloadUrl(f.key), '_blank', 'noopener');
    } catch (e: any) {
      setError(e?.message || t('myFiles.errorLoad'));
    }
  };

  const onPicked = async (ev: React.ChangeEvent<HTMLInputElement>) => {
    const file = ev.target.files?.[0];
    ev.target.value = '';
    if (!file) return;
    setBusy(file.name);
    setError('');
    try {
      await uploadMyFile(file);
      await load();
    } catch (e: any) {
      setError(e?.message || t('myFiles.errorUpload'));
    } finally {
      setBusy('');
    }
  };

  return (
    <SpaceBetween size="xs">
      <Box variant="h4">{t('myFiles.title')}</Box>
      <Box variant="small" color="text-body-secondary">{t('myFiles.hint')}</Box>
      <SpaceBetween direction="horizontal" size="xs">
        <Button iconName="refresh" onClick={load}>{t('browserPanel.refresh')}</Button>
        <Button iconName="upload" loading={!!busy} onClick={() => picker.current?.click()}>
          {t('myFiles.upload')}
        </Button>
        <input ref={picker} type="file" style={{ display: 'none' }} onChange={onPicked}
               aria-label={t('myFiles.upload')} />
      </SpaceBetween>
      {error && <StatusIndicator type="error">{error}</StatusIndicator>}
      {files && files.length === 0 && !error && <Box>{t('myFiles.empty')}</Box>}
      <ul style={{ listStyle: 'none', padding: 0, margin: 0, maxHeight: '30vh', overflowY: 'auto' }}>
        {files?.map((f) => (
          <li key={f.key} style={{ padding: '4px 0' }}>
            <Button variant="inline-link" onClick={() => onDownload(f)}>{f.name}</Button>
            <Box variant="small" display="inline" color="text-body-secondary">
              {'  '}{formatBytes(f.bytes)} · {new Date(f.modified).toLocaleString()}
            </Box>
          </li>
        ))}
      </ul>
    </SpaceBetween>
  );
};

export default MyFiles;
