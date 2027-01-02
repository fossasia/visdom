/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

var webpack = require('webpack');
var path = require('path');

module.exports = {
  entry: ['./js/main.js'],
  output: {
    path: path.join(__dirname, 'py/visdom/static/js'),
    filename: 'main.js',
    // the query keeps a cached chunk from outliving the build it belongs to
    chunkFilename: '[name].js?v=[contenthash]',
  },
  resolve: {
    alias: {
      // optional jsPDF features that Visdom does not use
      canvg: false,
      dompurify: false,
      html2canvas: false,
    },
    fallback: {
      net: false,
      dns: false,
      stream: require.resolve('stream-browserify'),
      zlib: require.resolve('browserify-zlib'),
      util: require.resolve('util'),
      https: require.resolve('https-browserify'),
      http: require.resolve('stream-http'),
      fetch: require.resolve('whatwg-fetch'),
    },
  },
  // one file per import(), because CI commits the build output by name
  optimization: {
    splitChunks: false,
  },
  module: {
    rules: [
      {
        test: /[\\/]node_modules[\\/]jspdf[\\/]/,
        parser: { dynamicImportMode: 'eager' },
      },
      {
        test: /\.js$/,
        exclude: /(node_modules|bower_components)/,
        loader: 'babel-loader',
        options: {
          presets: ['@babel/preset-env', '@babel/preset-react'],
          plugins: ['@babel/plugin-proposal-class-properties'],
        },
      },
      {
        test: /\.mjs$/,
        include: /node_modules/,
        type: 'javascript/auto',
        resolve: {
          fullySpecified: false,
        },
      },
      {
        test: /\.ttf$/,
        type: 'asset/inline',
        generator: { dataUrl: { encoding: 'base64', mimetype: 'font/ttf' } },
      },
      {
        test: /\.css$/,
        use: ['style-loader', 'css-loader'],
      },
      {
        test: /\.less$/,
        use: [
          'style-loader',
          'css-loader',
          {
            loader: 'less-loader',
            options: {
              lessOptions: {
                javascriptEnabled: true,
              },
            },
          },
        ],
      },
    ],
  },
  plugins: [
    new webpack.BannerPlugin('@generated'),
    new webpack.DefinePlugin({
      'process.env': JSON.stringify({}),
    }),
    // new webpack.ProvidePlugin({
    //   Buffer: ['buffer', 'Buffer']
    // })
  ],
};
