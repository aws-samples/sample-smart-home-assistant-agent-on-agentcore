import React, { useEffect, useState } from 'react';
import TopNavigation from '@cloudscape-design/components/top-navigation';
import AppLayout from '@cloudscape-design/components/app-layout';
import Box from '@cloudscape-design/components/box';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Spinner from '@cloudscape-design/components/spinner';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import { MqttClient } from './mqtt/MqttClient';
import { DEVICES, isReadOnly } from './devices/catalog';
import { devicesForBrand } from './devices/brandDevices';
import { LightDevice } from './components/LightDevice';
import { GenericDevice } from './components/GenericDevice';
import { SensorDevice } from './components/SensorDevice';
import Fan from './components/Fan';
import Oven from './components/Oven';
import RiceCooker from './components/RiceCooker';
import VirtualClock from './components/VirtualClock';
import MediaSync from './components/MediaSync';
import LoginPage from './auth/LoginPage';
import { getCurrentSession, refreshSession, getUserSub, ensureIotPolicyAttached, signOut, AuthTokens } from './auth/CognitoAuth';
import { currentBrand } from './auth/brand';
import { completeHostedSignIn } from './auth/HostedLogin';
import { useI18n } from './i18n';
import { detectInitialTheme, setTheme, Theme } from './theme/applyTheme';

const SUN_ICON = (
  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="12" cy="12" r="5" />
    <line x1="12" y1="1" x2="12" y2="3" />
    <line x1="12" y1="21" x2="12" y2="23" />
    <line x1="4.22" y1="4.22" x2="5.64" y2="5.64" />
    <line x1="18.36" y1="18.36" x2="19.78" y2="19.78" />
    <line x1="1" y1="12" x2="3" y2="12" />
    <line x1="21" y1="12" x2="23" y2="12" />
    <line x1="4.22" y1="19.78" x2="5.64" y2="18.36" />
    <line x1="18.36" y1="5.64" x2="19.78" y2="4.22" />
  </svg>
);
const MOON_ICON = (
  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" />
  </svg>
);

const App: React.FC = () => {
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [loginError, setLoginError] = useState('');
  const [userSub, setUserSub] = useState('');
  const [connected, setConnected] = useState(false);
  const [theme, setLocalTheme] = useState<Theme>(() => detectInitialTheme());
  const { t, language, setLanguage } = useI18n();

  useEffect(() => { setTheme(theme); }, [theme]);

  const startMqtt = async (idToken: string) => {
    // AttachPolicy is the workaround for IoT refusing authenticated Cognito
    // WebSocket connects. Idempotent + fast after the first time.
    try {
      await ensureIotPolicyAttached();
    } catch (e) {
      console.error('ensureIotPolicyAttached failed:', e);
    }
    const mqtt = MqttClient.getInstance();
    mqtt.onConnectionChange(setConnected);
    mqtt.connect(idToken).catch((err) => console.error('MQTT connect failed:', err));
  };

  // On load, refresh the cached Cognito session so MQTT + IoT policy attach
  // start on a freshly-issued idToken. Fall back to the stored session if
  // refresh fails. Back from managed login (an `oidc` brand), the code is
  // exchanged first and its brand-new tokens are used as they are.
  useEffect(() => {
    (async () => {
      try {
        const hosted = await completeHostedSignIn();
        if (hosted.status === 'error') setLoginError(hosted.message);
        let tokens: AuthTokens;
        if (hosted.status === 'signedIn') {
          tokens = hosted.tokens;
        } else {
          try { tokens = await refreshSession(); } catch { tokens = await getCurrentSession(); }
        }
        const sub = await getUserSub();
        setUserSub(sub);
        setIsAuthenticated(true);
        await startMqtt(tokens.idToken);
      } catch {
        setIsAuthenticated(false);
      } finally {
        setIsLoading(false);
      }
    })();
  }, []);

  const handleAuthenticated = async (tokens: AuthTokens) => {
    const sub = await getUserSub();
    setUserSub(sub);
    setIsAuthenticated(true);
    await startMqtt(tokens.idToken);
  };

  const handleLogout = () => {
    signOut();
    setIsAuthenticated(false);
    setUserSub('');
    MqttClient.getInstance().disconnect();
  };

  if (isLoading) {
    return (
      <Box textAlign="center" padding="xxxl">
        <SpaceBetween size="m" direction="vertical">
          <Spinner size="large" />
          <Box color="text-body-secondary">Loading…</Box>
        </SpaceBetween>
      </Box>
    );
  }

  if (!isAuthenticated) {
    return <LoginPage onAuthenticated={handleAuthenticated} initialError={loginError} />;
  }

  // The brand's accent tints the logo; brandConfig.ts only lets hex through.
  const brand = currentBrand();
  const logoColor = brand.color ?? '#0972d3';

  // Only this brand's devices: the ones the device Lambdas serve to its users.
  const devices = devicesForBrand(DEVICES, brand);

  // The screen-sync master. Looked up rather than hardcoded: the catalog marks it
  // with a `sync_mode` capability, so a second syncable light would be found here
  // without an edit — and if the device is ever removed, or the brand does not
  // sell it, the panel disappears instead of crashing on an undefined lookup.
  const tvBacklight = devices.find((d) => d.capabilities.sync_mode);

  const topNav = (
    <TopNavigation
      identity={{
        href: '#',
        title: `${brand.displayName} · ${t('app.title')}`,
        logo: {
          src: 'data:image/svg+xml;utf8,' + encodeURIComponent(
            `<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="${logoColor}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="12" rx="2"/><line x1="8" y1="20" x2="16" y2="20"/><line x1="12" y1="16" x2="12" y2="20"/></svg>`
          ),
          alt: 'logo',
        },
      }}
      utilities={[
        {
          type: 'button',
          text: language === 'en' ? '中文' : 'EN',
          ariaLabel: 'Language',
          onClick: () => setLanguage(language === 'en' ? 'zh' : 'en'),
        },
        {
          type: 'button',
          iconSvg: theme === 'dark' ? SUN_ICON : MOON_ICON,
          ariaLabel: theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode',
          onClick: () => {
            const next: Theme = theme === 'dark' ? 'light' : 'dark';
            setTheme(next);
            setLocalTheme(next);
          },
        },
        {
          type: 'button',
          text: t('app.signOut'),
          iconName: 'external',
          onClick: handleLogout,
        },
      ]}
      i18nStrings={{ overflowMenuTriggerText: 'More', overflowMenuTitleText: 'All' }}
    />
  );

  return (
    <>
      <div id="top-nav">{topNav}</div>
      <AppLayout
        toolsHide
        navigationHide
        headerSelector="#top-nav"
        content={
          <div>
            <div className="sim-connection-row">
              {connected ? (
                <StatusIndicator type="success">{t('app.connected')}</StatusIndicator>
              ) : (
                <StatusIndicator type="stopped">{t('app.disconnected')}</StatusIndicator>
              )}
            </div>
            {/* The props a scene needs, above the device wall: a clock, because a
                scheduled scene is keyed on a wall-clock time and "every day at
                23:00" is abstract without one; and a screen plus a speaker, so
                "movie night" and "music feast" drive the backlight from something
                rather than just setting a colour. Both sit outside the grid — they
                are not devices, and the grid is rendered from the catalog. */}
            <div className="sim-props-row">
              <VirtualClock />
              {tvBacklight && <MediaSync device={tvBacklight} userSub={userSub} />}
            </div>
            {/* Rendered from the catalog rather than a hardcoded list, so a
                device added there appears here with controls bounded by the
                same capability declaration the control Lambda validates
                against.

                Component choice is by shape, not by device: anything with
                colour renders through the effect engine, sensors get the
                readings panel, and the rest fall back to generated controls.
                Fan, oven and cooker keep their hand-drawn visuals — spinning
                blades and rising steam are most of what makes the simulator
                read as a device rather than a form. */}
            <div className="dashboard-grid">
              {devices.map((device) => {
                const key = device.deviceId;
                if (isReadOnly(device)) {
                  return <SensorDevice key={key} device={device} userSub={userSub} />;
                }
                if (device.capabilities.color || device.capabilities.segments) {
                  return <LightDevice key={key} device={device} userSub={userSub} />;
                }
                switch (device.deviceType) {
                  case 'fan':
                    return <Fan key={key} device={device} userSub={userSub} />;
                  case 'oven':
                    return <Oven key={key} device={device} userSub={userSub} />;
                  case 'rice_cooker':
                    return <RiceCooker key={key} device={device} userSub={userSub} />;
                  default:
                    return <GenericDevice key={key} device={device} userSub={userSub} />;
                }
              })}
            </div>
          </div>
        }
      />
    </>
  );
};

export default App;
