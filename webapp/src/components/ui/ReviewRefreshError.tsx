import { Button } from '@telegram-apps/telegram-ui';
import { tr } from '../../lib/i18n';

export function ReviewRefreshError({ error, retry }: { error: Error; retry: () => void }) {
  return (
    <div className="error-box" role="alert">
      <div>{tr("审核信息刷新失败，当前显示的是上次加载的内容。")}</div>
      <div>{error.message}</div>
      <Button size="s" mode="outline" onClick={retry}>{tr("重试")}</Button>
    </div>
  );
}
