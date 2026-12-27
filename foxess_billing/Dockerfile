ARG BUILD_FROM
FROM $BUILD_FROM
RUN apk add --no-cache tzdata poppler-utils \
 && pip3 install --no-cache-dir "flask>=3.0" "requests>=2.31"
COPY app/ /app/
COPY run.sh /run.sh
RUN chmod a+x /run.sh
CMD [ "/run.sh" ]
