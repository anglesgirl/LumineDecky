const manifest = {"name":"Lumine Linux"};
const API_VERSION = 2;
const internalAPIConnection = window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit;
if (!internalAPIConnection) {
    throw new Error('[@decky/api]: Failed to connect to the loader as as the loader API was not initialized. This is likely a bug in Decky Loader.');
}
let api;
try {
    api = internalAPIConnection.connect(API_VERSION, manifest.name);
}
catch {
    api = internalAPIConnection.connect(1, manifest.name);
    console.warn(`[@decky/api] Requested API version ${API_VERSION} but the running loader only supports version 1. Some features may not work.`);
}
if (api._version != API_VERSION) {
    console.warn(`[@decky/api] Requested API version ${API_VERSION} but the running loader only supports version ${api._version}. Some features may not work.`);
}
const callable = api.callable;
const definePlugin = (fn) => {
    return (...args) => {
        return fn(...args);
    };
};

var DefaultContext = {
  color: undefined,
  size: undefined,
  className: undefined,
  style: undefined,
  attr: undefined
};
var IconContext = SP_REACT.createContext && /*#__PURE__*/SP_REACT.createContext(DefaultContext);

var _excluded = ["attr", "size", "title"];
function _objectWithoutProperties(source, excluded) { if (source == null) return {}; var target = _objectWithoutPropertiesLoose(source, excluded); var key, i; if (Object.getOwnPropertySymbols) { var sourceSymbolKeys = Object.getOwnPropertySymbols(source); for (i = 0; i < sourceSymbolKeys.length; i++) { key = sourceSymbolKeys[i]; if (excluded.indexOf(key) >= 0) continue; if (!Object.prototype.propertyIsEnumerable.call(source, key)) continue; target[key] = source[key]; } } return target; }
function _objectWithoutPropertiesLoose(source, excluded) { if (source == null) return {}; var target = {}; for (var key in source) { if (Object.prototype.hasOwnProperty.call(source, key)) { if (excluded.indexOf(key) >= 0) continue; target[key] = source[key]; } } return target; }
function _extends() { _extends = Object.assign ? Object.assign.bind() : function (target) { for (var i = 1; i < arguments.length; i++) { var source = arguments[i]; for (var key in source) { if (Object.prototype.hasOwnProperty.call(source, key)) { target[key] = source[key]; } } } return target; }; return _extends.apply(this, arguments); }
function ownKeys(e, r) { var t = Object.keys(e); if (Object.getOwnPropertySymbols) { var o = Object.getOwnPropertySymbols(e); r && (o = o.filter(function (r) { return Object.getOwnPropertyDescriptor(e, r).enumerable; })), t.push.apply(t, o); } return t; }
function _objectSpread(e) { for (var r = 1; r < arguments.length; r++) { var t = null != arguments[r] ? arguments[r] : {}; r % 2 ? ownKeys(Object(t), true).forEach(function (r) { _defineProperty(e, r, t[r]); }) : Object.getOwnPropertyDescriptors ? Object.defineProperties(e, Object.getOwnPropertyDescriptors(t)) : ownKeys(Object(t)).forEach(function (r) { Object.defineProperty(e, r, Object.getOwnPropertyDescriptor(t, r)); }); } return e; }
function _defineProperty(obj, key, value) { key = _toPropertyKey(key); if (key in obj) { Object.defineProperty(obj, key, { value: value, enumerable: true, configurable: true, writable: true }); } else { obj[key] = value; } return obj; }
function _toPropertyKey(t) { var i = _toPrimitive(t, "string"); return "symbol" == typeof i ? i : i + ""; }
function _toPrimitive(t, r) { if ("object" != typeof t || !t) return t; var e = t[Symbol.toPrimitive]; if (void 0 !== e) { var i = e.call(t, r); if ("object" != typeof i) return i; throw new TypeError("@@toPrimitive must return a primitive value."); } return ("string" === r ? String : Number)(t); }
function Tree2Element(tree) {
  return tree && tree.map((node, i) => /*#__PURE__*/SP_REACT.createElement(node.tag, _objectSpread({
    key: i
  }, node.attr), Tree2Element(node.child)));
}
function GenIcon(data) {
  return props => /*#__PURE__*/SP_REACT.createElement(IconBase, _extends({
    attr: _objectSpread({}, data.attr)
  }, props), Tree2Element(data.child));
}
function IconBase(props) {
  var elem = conf => {
    var {
        attr,
        size,
        title
      } = props,
      svgProps = _objectWithoutProperties(props, _excluded);
    var computedSize = size || conf.size || "1em";
    var className;
    if (conf.className) className = conf.className;
    if (props.className) className = (className ? className + " " : "") + props.className;
    return /*#__PURE__*/SP_REACT.createElement("svg", _extends({
      stroke: "currentColor",
      fill: "currentColor",
      strokeWidth: "0"
    }, conf.attr, attr, svgProps, {
      className: className,
      style: _objectSpread(_objectSpread({
        color: props.color || conf.color
      }, conf.style), props.style),
      height: computedSize,
      width: computedSize,
      xmlns: "http://www.w3.org/2000/svg"
    }), title && /*#__PURE__*/SP_REACT.createElement("title", null, title), props.children);
  };
  return IconContext !== undefined ? /*#__PURE__*/SP_REACT.createElement(IconContext.Consumer, null, conf => elem(conf)) : elem(DefaultContext);
}

// THIS FILE IS AUTO GENERATED
function FaCloud (props) {
  return GenIcon({"attr":{"viewBox":"0 0 640 512"},"child":[{"tag":"path","attr":{"d":"M537.6 226.6c4.1-10.7 6.4-22.4 6.4-34.6 0-53-43-96-96-96-19.7 0-38.1 6-53.3 16.2C367 64.2 315.3 32 256 32c-88.4 0-160 71.6-160 160 0 2.7.1 5.4.2 8.1C40.2 219.8 0 273.2 0 336c0 79.5 64.5 144 144 144h368c70.7 0 128-57.3 128-128 0-61.9-44-113.6-102.4-125.4z"},"child":[]}]})(props);
}

const getStatus = callable("get_status");
const startVpn = callable("start_vpn");
const stopVpn = callable("stop_vpn");
const updateConfig = callable("update_config");
const diagnoseNetwork = callable("diagnose_network");
const upgradePlugin = callable("upgrade_plugin");
const panelStyle = {
    display: "flex",
    flexDirection: "column",
    gap: 12,
    width: "100%",
    maxWidth: "100%",
    minWidth: 0,
    boxSizing: "border-box",
    padding: 12,
    overflowX: "hidden",
    color: "inherit",
};
const buttonStyle = {
    display: "block",
    width: "100%",
    maxWidth: "100%",
    minWidth: 0,
    minHeight: 48,
    boxSizing: "border-box",
    padding: "12px 16px",
    border: "1px solid rgba(255,255,255,0.12)",
    borderRadius: 4,
    background: "rgba(255,255,255,0.08)",
    color: "inherit",
    fontFamily: "inherit",
    fontSize: "1em",
    textAlign: "left",
    whiteSpace: "normal",
    overflowWrap: "anywhere",
    cursor: "pointer",
};
function NavButton(props) {
    const [focused, setFocused] = SP_REACT.useState(false);
    return SP_JSX.jsx("button", { type: "button", autoFocus: props.autoFocus, tabIndex: 0,
        style: { ...buttonStyle, opacity: props.disabled ? 0.7 : 1,
            outline: focused ? "2px solid #1a9fff" : "none", outlineOffset: -2,
            background: focused ? "rgba(26,159,255,0.35)" : buttonStyle.background },
        disabled: props.disabled, onClick: props.onClick,
        onFocus: () => setFocused(true), onBlur: () => setFocused(false),
        children: props.children });
}
function panelKeyNav(e) {
    const keys = ["ArrowDown","ArrowUp","ArrowRight","ArrowLeft"];
    if (!keys.includes(e.key)) return;
    const root = e.currentTarget;
    const btns = Array.from(root.querySelectorAll("button:not([disabled])"));
    if (!btns.length) return;
    const i = btns.indexOf(document.activeElement);
    const down = e.key === "ArrowDown" || e.key === "ArrowRight";
    const next = i < 0 ? btns[0] : btns[(i + (down ? 1 : -1) + btns.length) % btns.length];
    next.focus(); e.preventDefault();
}
function Content() {
    const [status, setStatus] = SP_REACT.useState({ ok: false, running: false });
    const [busy, setBusy] = SP_REACT.useState(false);
    const [notice, setNotice] = SP_REACT.useState("");
    const refresh = SP_REACT.useCallback(async () => {
        try {
            setStatus(await getStatus());
        }
        catch (error) {
            setStatus({ ok: false, running: false, error: String(error) });
        }
    }, []);
    SP_REACT.useEffect(() => {
        void refresh();
        const timer = window.setInterval(() => void refresh(), 5000);
        return () => window.clearInterval(timer);
    }, [refresh]);
    const runAction = async (action) => {
        setBusy(true);
        setNotice("");
        try {
            const result = await action();
            setNotice(result.ok ? (result.message ?? "完成") + (result.note ?? "") : (result.error ?? "操作失败"));
            await refresh();
        }
        catch (error) {
            setNotice(String(error));
        }
        finally {
            setBusy(false);
        }
    };
    return (SP_JSX.jsxs("div", { style: panelStyle, onKeyDown: panelKeyNav, children: [SP_JSX.jsx(NavButton, { autoFocus: true, disabled: busy, onClick: () => void runAction(status.running ? stopVpn : startVpn), children: busy ? "处理中…" : status.running ? "停止 Lumine" : "启动 Lumine" }), SP_JSX.jsx(NavButton, { disabled: busy, onClick: () => void runAction(updateConfig), children: busy ? "处理中…" : "更新并检查规则" }), SP_JSX.jsx(NavButton, { disabled: busy || !status.running, onClick: () => void runAction(diagnoseNetwork), children: busy ? "处理中…" : "对照诊断（3站点）" }), SP_JSX.jsx(NavButton, { disabled: busy, onClick: () => void runAction(upgradePlugin), children: busy ? "处理中…" : "检查插件更新" }), SP_JSX.jsxs("div", { style: {
                    width: "100%",
                    maxWidth: "100%",
                    minWidth: 0,
                    boxSizing: "border-box",
                    lineHeight: 1.5,
                    whiteSpace: "pre-wrap",
                    overflowWrap: "anywhere",
                    wordBreak: "break-word",
                }, children: [SP_JSX.jsxs("div", { children: [SP_JSX.jsx("b", { children: "\u72B6\u6001\uFF1A" }), status.running ? "运行中" : "已停止"] }), SP_JSX.jsxs("div", { children: [SP_JSX.jsx("b", { children: "\u6838\u5FC3\uFF1A" }), status.version ?? "sing-box"] }), SP_JSX.jsxs("div", { children: [SP_JSX.jsx("b", { children: "\u63D2\u4EF6\uFF1A" }), "v" + (status.plugin_version ?? "?")] }), SP_JSX.jsxs("div", { children: [SP_JSX.jsx("b", { children: "\u914D\u7F6E\uFF1A" }), status.config_updated ?? "尚未读取"] }), SP_JSX.jsxs("div", { children: [SP_JSX.jsx("b", { children: "\u540E\u53F0\u6743\u9650\uFF1A" }), status.backend_uid === undefined ? "未知" : status.backend_uid === 0 ? "root (UID 0)" : `UID ${status.backend_uid}`] }), SP_JSX.jsxs("div", { children: [SP_JSX.jsx("b", { children: "TUN \u8BBE\u5907\uFF1A" }), status.tun_device_available === undefined ? "未知" : status.tun_device_available ? "可用" : "缺失"] }), SP_JSX.jsxs("div", { children: [SP_JSX.jsx("b", { children: "NET_ADMIN\uFF1A" }), status.cap_net_admin === undefined || status.cap_net_admin === null ? "未知" : status.cap_net_admin ? "可用" : "缺失"] }), SP_JSX.jsx("div", { style: { marginTop: 8, opacity: 0.8 }, children: "\u5927\u9646\u76EE\u7684 IP \u6309 GeoIP \u76F4\u8FDE\uFF1B\u4FDD\u7559 DNS HTTPS/SVCB \u4E0E UDP/443\uFF0C\u8BA9\u5E94\u7528\u81EA\u884C\u534F\u5546 ECH/H3\u3002sing-box \u65E0\u6CD5\u6309 ECH/ALPN \u52A8\u6001\u5206\u6D41\uFF0C\u56E0\u6B64\u5168\u5C40 TCP TLS \u5206\u7247\u53EF\u80FD\u4E5F\u4F5C\u7528\u4E8E\u652F\u6301 ECH \u7684 TCP \u4F1A\u8BDD\u3002" }), notice && SP_JSX.jsx("div", { style: { marginTop: 8 }, children: notice }), status.error && SP_JSX.jsx("div", { style: { marginTop: 8, color: "#ff8a8a" }, children: status.error }), status.log_tail && !status.running && (SP_JSX.jsxs("details", { style: { marginTop: 8 }, children: [SP_JSX.jsx("summary", { children: "\u6700\u8FD1\u65E5\u5FD7" }), SP_JSX.jsx("div", { style: {
                                    maxHeight: 180,
                                    overflowY: "auto",
                                    overflowX: "hidden",
                                    whiteSpace: "pre-wrap",
                                    overflowWrap: "anywhere",
                                    wordBreak: "break-word",
                                    fontSize: "0.85em",
                                }, children: status.log_tail })] }))] })] }));
}
class ContentErrorBoundary extends SP_REACT.Component {
    constructor() {
        super(...arguments);
        this.state = { error: null };
    }
    static getDerivedStateFromError(error) {
        return { error: error instanceof Error ? error.message : String(error) };
    }
    render() {
        if (this.state.error) {
            return (SP_JSX.jsxs("div", { style: { ...panelStyle, overflowWrap: "anywhere", color: "#ff8a8a" }, children: [SP_JSX.jsx("b", { children: "Lumine \u9762\u677F\u6E32\u67D3\u5931\u8D25" }), SP_JSX.jsx("pre", { style: { whiteSpace: "pre-wrap", overflowWrap: "anywhere", fontFamily: "inherit" }, children: this.state.error })] }));
        }
        return this.props.children;
    }
}
var index = definePlugin(() => ({
    name: "Lumine Linux",
    titleView: SP_JSX.jsx(SP_JSX.Fragment, { children: "Lumine Linux" }),
    content: SP_JSX.jsx(ContentErrorBoundary, { children: SP_JSX.jsx(Content, {}) }),
    icon: SP_JSX.jsx(FaCloud, {}),
}));

export { index as default };
//# sourceMappingURL=index.js.map
