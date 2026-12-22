import { useState, useSyncExternalStore } from "react";
import { ChevronRight, Download } from "lucide-react";
import type { createPwaInstall } from "../lib/pwa-install";
import { DialogClose, ModalDialog } from "./modal-dialog";

type InstallControl = ReturnType<typeof createPwaInstall>;
const label = "安装到桌面";

export function PwaInstallButton({ install }: { install: InstallControl }) {
  const status = useSyncExternalStore(install.subscribe, install.getStatus);
  return status === "installed" ? null : <InstallButton install={install} />;
}

function InstallButton({ install }: { install: InstallControl }) {
  const [guideOpen, setGuideOpen] = useState(false);

  async function handleClick() {
    if (await install.requestInstall() === "guide") setGuideOpen(true);
  }

  return (
    <>
      <button
        className="pwa-install-button"
        type="button"
        title={label}
        aria-label={label}
        onClick={handleClick}
      >
        <span className="pwa-install-icon">
          <Download aria-hidden="true" />
        </span>
        <span className="pwa-install-label">{label}</span>
        <ChevronRight className="pwa-install-arrow" aria-hidden="true" />
      </button>
      {guideOpen && (
        <ModalDialog
          className="pwa-install-guide"
          aria-labelledby="pwa-install-title"
          onDismiss={() => setGuideOpen(false)}
        >
          <div className="pwa-install-guide-heading">
            <h3 id="pwa-install-title">{label}</h3>
            <DialogClose label="关闭安装指南" />
          </div>
          <p>
            {window.isSecureContext
              ? "当前浏览器未提供一键安装提示。浏览器可能仅支持通过菜单手动添加，或尚未满足安装条件。"
              : "当前连接不是安全上下文（例如通过局域网 HTTP 访问），浏览器可能不会提供一键安装提示。可改用 HTTPS，或查看浏览器菜单是否提供手动添加。"}
          </p>
          <ul>
            <li><strong>Chrome 桌面</strong>：右上角「⋮」→「投放、保存和分享」→「将页面安装为应用」（如有此选项）。</li>
            <li><strong>Safari（Mac）</strong>：「文件」→「添加到程序坞」。</li>
            <li><strong>Safari（iPhone / iPad）</strong>：「分享」→「添加到主屏幕」。如有「作为网页 App 打开」开关，请打开它。</li>
          </ul>
        </ModalDialog>
      )}
    </>
  );
}
