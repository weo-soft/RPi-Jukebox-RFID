import { useEffect, useState } from 'react';

import AppSettingsContext from './context';
import request from '../../utils/request';

const AppSettingsProvider = ({ children, retryDelayMs = 2000 }) => {
  const [isLoaded, setIsLoaded] = useState(false);
  const [settings, setSettings] = useState({});

  useEffect(() => {
    let cancelled = false;
    let timer = null;

    const loadAppSettings = async () => {
      const { result, error } = await request('getAppSettings');
      if (cancelled) return;

      if (result) {
        setSettings(result);
        setIsLoaded(true);
        return;
      }
      if (error) {
        console.error('Error loading AppSettings');
      }
      timer = setTimeout(loadAppSettings, retryDelayMs);
    };

    loadAppSettings();
    return () => {
      cancelled = true;
      if (timer !== null) clearTimeout(timer);
    };
  }, [retryDelayMs]);

  const context = {
    isLoaded,
    setSettings,
    settings,
  };

  return(
    <AppSettingsContext.Provider value={context}>
      { children }
    </AppSettingsContext.Provider>
  )
};

export default AppSettingsProvider;
