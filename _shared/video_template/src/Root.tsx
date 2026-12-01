import React from 'react';
import {Composition} from 'remotion';
import {calculateMainVideoMetadata, MainVideo} from './MainVideo';
import type {MainVideoProps} from './MainVideo';

const defaultProps: MainVideoProps = {
  format: '9:16',
};

export const RemotionRoot: React.FC = () => {
  return (
    <Composition
      id="MainVideo"
      component={MainVideo}
      durationInFrames={180}
      fps={30}
      width={1080}
      height={1920}
      defaultProps={defaultProps}
      calculateMetadata={calculateMainVideoMetadata}
    />
  );
};
